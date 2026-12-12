import os
import asyncio
import base64
import binascii
import secrets
import re
import time
import threading
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from pydantic import BaseModel, Field
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, RedirectResponse
from app.api.routes import router, clear_knowledge_index, system_status, upload_document, upload_status, document_versions, delete_knowledge_document, ingest_website, get_sessions, delete_session
from app.config import settings
from app.utils.logger import get_logger
from app.core.security import Identity, _current, authenticate, reader_route_allowed, limiter, audit, identity
from app.core.evaluation import QueryMonitoringMiddleware

logger = get_logger(__name__)

_PRODUCTION_SECURITY_FLAGS = (
    "SECURITY_REQUIRE_HTTPS", "SECURITY_OFFLINE_LOCK",
    "SECURITY_RATE_LIMIT", "SECURITY_SCAN_UPLOADS", "SECURITY_AUDIT_ENABLED",
    "SECURITY_PROMPT_SCREEN", "SECURITY_PII_MASKING",
)

def bundled_assets_ready():
    directory=Path(frontend_dir)
    return all((directory/p).is_file() for p in ("css/tailwind.generated.css","vendor/lucide.js","vendor/inter/400.css"))


def validate_production_settings():
    """Fail closed before taking the data lock or starting background workers."""
    if not settings.APP_PRODUCTION:
        return
    errors = []
    if len(settings.APP_ACCESS_PASSWORD.strip()) < 16:
        errors.append("APP_ACCESS_PASSWORD must contain at least 16 characters")
    if settings.APP_ALLOW_LOCAL_UNAUTHENTICATED:
        errors.append("APP_ALLOW_LOCAL_UNAUTHENTICATED must be false")
    for flag in _PRODUCTION_SECURITY_FLAGS:
        if not getattr(settings, flag):
            errors.append(f"{flag} must be true")
    if not bundled_assets_ready():
        errors.append("Required bundled frontend assets are missing from frontend/css or frontend/vendor")
    if errors:
        raise RuntimeError("Production configuration invalid: " + "; ".join(errors))


def initialize_storage():
    """Use the configured persistent volume without copying private seed data."""
    settings.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    settings.DB_DIR.mkdir(parents=True, exist_ok=True)

def prewarm_query_stack():
    """Move lazy query-service and local-index initialization out of first chat turn."""
    from app.api.routes import get_chat_history, get_generator, get_retriever
    retriever=get_retriever()
    retriever.vector_store.architecture_snapshot()
    get_generator()
    get_chat_history()

@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_production_settings()
    initialize_storage()
    from contextlib import nullcontext
    from app.core.security_crypto import offline_lock
    lock=offline_lock(settings.DB_DIR) if settings.SECURITY_OFFLINE_LOCK else nullcontext()
    with lock:
        if settings.PERF_PREWARM_QUERY_STACK:
            try:
                await asyncio.to_thread(prewarm_query_stack)
                logger.info("Query stack warm-up complete")
            except Exception as exc:
                logger.warning("Query stack warm-up unavailable (%s); lazy initialization remains enabled",type(exc).__name__)
        try:
            async with run_workers(app):
                yield
        finally:
            from app.api.routes import close_tts_stream_client
            await close_tts_stream_client()

@asynccontextmanager
async def run_workers(app):
    scheduler=None
    upload_worker=None
    if settings.PERF_PERSISTENT_JOBS:
        from app.api.routes import queued_ingestion
        from app.core.job_queue import start_queue
        upload_worker=start_queue(queued_ingestion)
    if settings.KNOWLEDGE_SYNC_ENABLED:
        from app.api.routes import get_vector_store
        from app.core.knowledge_sync import start_scheduler
        scheduler=start_scheduler(get_vector_store)
    try:yield
    finally:
        if upload_worker:
            upload_worker[0].set()
            upload_worker[1].join()
        if scheduler:
            scheduler[0].set()
            scheduler[1].join()

app = FastAPI(
    title="Re-ranking RAG API",
    description="A production-ready Retrieval-Augmented Generation API with two-stage retrieval (Vector Search + Cross-Encoder Reranking).",
    version="1.0.0",
    lifespan=lifespan
)
app.add_middleware(QueryMonitoringMiddleware)

_ADMIN_SESSIONS: dict[str, float] = {}
_ADMIN_SESSIONS_LOCK = threading.Lock()
_ADMIN_SESSION_TTL = 12 * 3600

def _valid_admin_session(token: str | None) -> bool:
    if not token:
        return False
    now = time.time()
    with _ADMIN_SESSIONS_LOCK:
        exp = _ADMIN_SESSIONS.get(token)
        if not exp or exp < now:
            _ADMIN_SESSIONS.pop(token, None)
            return False
        return True

def _create_admin_session() -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _ADMIN_SESSIONS_LOCK:
        for k, exp in list(_ADMIN_SESSIONS.items()):
            if exp < now:
                _ADMIN_SESSIONS.pop(k, None)
        _ADMIN_SESSIONS[token] = now + _ADMIN_SESSION_TTL
    return token

def _revoke_admin_session(token: str | None) -> None:
    if not token:
        return
    with _ADMIN_SESSIONS_LOCK:
        _ADMIN_SESSIONS.pop(token, None)

def _is_loopback_request(request: Request) -> bool:
    """Recognize direct localhost and explicitly enabled Docker host-loopback traffic."""
    if not request.client or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return False
    if any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto")):
        return False
    if request.client.host in {"127.0.0.1", "::1"}:
        return True
    return settings.APP_DOCKER_LOOPBACK and request.client.host == settings.APP_DOCKER_GATEWAY_IP

@app.middleware("http")
async def protect_owner_data(request: Request, call_next):
    path=request.url.path;method=request.method
    admin_path=path.startswith("/admin/")
    admin_api=path.startswith("/admin/api/")
    private_api=path.startswith("/api/v1/") or admin_api
    remote_protected=private_api or admin_path or path in {"/","/chat","/reader","/documents"}
    public=path in {"/healthz","/admin","/admin/","/admin/api/login","/admin/api/logout"} or path.startswith("/static/")
    actor=Identity("anonymous","anonymous")
    def reject(status,detail,event,headers=None):
        audit(event,path,status,actor)
        return JSONResponse({"detail":detail},status_code=status,headers={"Cache-Control":"no-store",**(headers or {})})
    loopback=_is_loopback_request(request)
    # Remote credentials and private data must never travel over plain HTTP,
    # even when APP_PRODUCTION was accidentally left disabled.
    if remote_protected and not loopback:
        if request.url.scheme != "https":
            return reject(426,"HTTPS is required for remote protected access","tls_required")
    if private_api and not loopback:
        missing_flags=[flag for flag in _PRODUCTION_SECURITY_FLAGS if not getattr(settings,flag)]
        if missing_flags:
            return reject(503,"Remote API access is disabled until required security settings are enabled: " + ", ".join(missing_flags),"remote_security_denied")
    # Only static assets may be fetched directly. HTML is always served by
    # the page routes so authentication, bundled assets and CSP cannot be bypassed.
    if path.startswith("/static/") and (len(path.split("/"))<4 or path.split("/")[2] not in {"css","js","vendor"} or path.lower().endswith((".html",".htm"))):
        return reject(404,"Static resource not found","static_denied")
    if (settings.SECURITY_REQUIRE_HTTPS and not loopback and request.url.scheme=="https"
        and path=="/" and not bundled_assets_ready()):
        return reject(503,"Remote pages require the bundled frontend assets in frontend/css and frontend/vendor.","assets_required")
    if not public:
        if (settings.SECURITY_REQUIRE_HTTPS or admin_path) and not loopback and request.url.scheme!="https":
            return reject(426,"HTTPS is required for remote access","tls_required")
        ip=request.client.host if request.client else "unknown"
        # Limit credential attempts before expensive password derivation. Successful
        # requests are limited separately by authenticated actor and operation.
        admin_password=settings.APP_ADMIN_PASSWORD
        if admin_path:
            if loopback and not settings.APP_PRODUCTION:
                admin_password=admin_password or "adminpass"
            elif len(admin_password.strip())<16 or admin_password=="adminpass":
                return reject(503,"Remote admin access requires a strong APP_ADMIN_PASSWORD.","admin_disabled")
        raw=request.headers.get("authorization","")
        if admin_path and _valid_admin_session(request.cookies.get("rag_admin_session")):
            actor=Identity(settings.APP_ADMIN_USERNAME)
        elif raw:
            if settings.SECURITY_RATE_LIMIT:
                wait=limiter.check(("auth",ip),settings.SECURITY_AUTH_PER_MINUTE,60)
                if wait:return reject(429,"Authentication rate limit exceeded","rate_limited",{"Retry-After":str(wait)})
            if len(raw)<=4096:
                try:
                    scheme,value=raw.split(" ",1)
                    username,password=base64.b64decode(value,validate=True).decode("utf-8").split(":",1)
                    if scheme.lower()=="basic":
                        if admin_path:
                            if (secrets.compare_digest(username.encode(),settings.APP_ADMIN_USERNAME.encode()) and
                                secrets.compare_digest(password.encode(),admin_password.encode())):
                                actor=Identity(settings.APP_ADMIN_USERNAME)
                        else:
                            from starlette.concurrency import run_in_threadpool
                            actor=await run_in_threadpool(authenticate,username,password) or actor
                except (ValueError,UnicodeError,binascii.Error):pass
        elif not admin_path and loopback and settings.APP_ALLOW_LOCAL_UNAUTHENTICATED and not settings.APP_ACCESS_PASSWORD:
            actor=Identity(settings.APP_ACCESS_USERNAME)
        if actor.role=="anonymous":
            headers = None if admin_path else {"WWW-Authenticate": 'Basic realm="RAG", charset="UTF-8"'}
            return reject(401,"Authentication required","auth_denied",headers)
        if private_api and not loopback and not admin_path and actor.role=="owner" and len(settings.APP_ACCESS_PASSWORD.strip())<16:
            return reject(503,"Remote owner access requires an APP_ACCESS_PASSWORD of at least 16 characters.","remote_security_denied")
        # Basic auth is sent on every request. Do not count valid auth against
        # the brute-force bucket (separate API rate limit handles valid traffic).
        if raw and settings.SECURITY_RATE_LIMIT:
            with limiter.lock:
                key=("auth",ip)
                if key in limiter.entries:
                    t,n=limiter.entries[key];limiter.entries[key]=(t,max(0,n-1))
        if actor.role=="reader" and not reader_route_allowed(path,method):
            return reject(403,"This role cannot access this resource","role_denied")
        if path in {"/api/v1/upload", "/api/v1/ingest-website"} and method=="POST":
            return reject(403,"File and website indexing are only available through the Admin Console.","admin_only_denied")
        if path.startswith("/api/v1/knowledge/documents/") and method=="DELETE":
            return reject(403,"File deletion is only available through the Admin Console.","admin_only_denied")
        if (settings.SECURITY_REQUIRE_HTTPS and not loopback and request.url.scheme=="https"
            and path in {"/chat","/documents","/admin/"} and not bundled_assets_ready()):
            return reject(503,"Protected remote pages require the bundled frontend assets in frontend/css and frontend/vendor.","assets_required")
        if method not in {"GET","HEAD","OPTIONS"}:
            origin=request.headers.get("origin")
            if request.headers.get("sec-fetch-site")=="cross-site" or (origin and origin!=f"{request.url.scheme}://{request.url.netloc}"):
                return reject(403,"Cross-origin request denied","csrf_denied")
        if settings.SECURITY_RATE_LIMIT and private_api:
            category="query" if path in {"/api/v1/query","/api/v1/query/stream"} else "upload" if path in {"/api/v1/upload","/api/v1/ingest-website","/admin/api/upload","/admin/api/ingest-website"} else "api"
            limit={"query":settings.SECURITY_QUERY_PER_MINUTE,"upload":settings.SECURITY_UPLOAD_PER_MINUTE,"api":settings.SECURITY_API_PER_MINUTE}[category]
            wait=limiter.check((actor.name,actor.role,category),limit,60)
            if wait:return reject(429,"Request rate limit exceeded","rate_limited",{"Retry-After":str(wait)})
    if method in {"POST","PUT"} and private_api:
        try:length=int(request.headers.get("content-length","-1"))
        except ValueError:length=-1
        if length<0:return reject(411,"Content-Length required","length_required")
        limit=settings.MAX_UPLOAD_BYTES+65536 if path in {"/api/v1/upload","/admin/api/upload"} else 512*1024
        if length>limit:return reject(413,"Request exceeds size limit","size_denied")
    token=_current.set(actor)
    try:
        response=await call_next(request)
        if not public:
            response.headers["Cache-Control"]="no-store"
            if private_api:audit("request",path,response.status_code,actor)
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["X-Frame-Options"]="DENY"
        response.headers["Referrer-Policy"]="no-referrer"
        csp="frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"
        if bundled_assets_ready():
            csp+="; default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data: blob:; connect-src 'self'; media-src 'self' data: blob:"
        response.headers["Content-Security-Policy"]=csp
        response.headers["Permissions-Policy"]="camera=(), geolocation=(), microphone=(self)"
        if request.url.scheme=="https":response.headers["Strict-Transport-Security"]="max-age=31536000"
        return response
    finally:_current.reset(token)

@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "running"}

app.include_router(router, prefix="/api/v1")
class AdminLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)

@app.post("/admin/api/login", include_in_schema=False)
def admin_login(req: AdminLoginRequest, request: Request):
    loopback=_is_loopback_request(request)
    if not loopback and request.url.scheme!="https":
        return JSONResponse({"detail":"HTTPS is required for remote access"},status_code=426,headers={"Cache-Control":"no-store"})
    admin_password=settings.APP_ADMIN_PASSWORD
    if loopback and not settings.APP_PRODUCTION:
        admin_password=admin_password or "adminpass"
    elif len(admin_password.strip())<16 or admin_password=="adminpass":
        return JSONResponse({"detail":"Remote admin access requires a strong APP_ADMIN_PASSWORD."},status_code=503,headers={"Cache-Control":"no-store"})
    ip=request.client.host if request.client else "unknown"
    if settings.SECURITY_RATE_LIMIT:
        wait=limiter.check(("auth",ip),settings.SECURITY_AUTH_PER_MINUTE,60)
        if wait:
            return JSONResponse({"detail":"Authentication rate limit exceeded"},status_code=429,headers={"Cache-Control":"no-store","Retry-After":str(wait)})
    valid=(secrets.compare_digest(req.username.encode(),settings.APP_ADMIN_USERNAME.encode()) and
           secrets.compare_digest(req.password.encode(),admin_password.encode()))
    if not valid:
        audit("auth_denied","/admin/api/login",401,Identity("anonymous","anonymous"))
        return JSONResponse({"detail":"Invalid admin username or password"},status_code=401,headers={"Cache-Control":"no-store"})
    token=_create_admin_session()
    audit("admin_login","/admin/api/login",200,Identity(settings.APP_ADMIN_USERNAME))
    response=JSONResponse({"authenticated":True},headers={"Cache-Control":"no-store"})
    response.set_cookie("rag_admin_session",token,httponly=True,samesite="lax",secure=(request.url.scheme=="https"),path="/admin/",max_age=_ADMIN_SESSION_TTL)
    return response

@app.post("/admin/api/logout", include_in_schema=False)
def admin_logout(request: Request):
    _revoke_admin_session(request.cookies.get("rag_admin_session"))
    response=JSONResponse({"authenticated":False},headers={"Cache-Control":"no-store"})
    response.delete_cookie("rag_admin_session",path="/admin/")
    return response

# All admin operations share the dedicated /admin/ authentication realm.
app.add_api_route("/admin/api/status",system_status,methods=["GET"],include_in_schema=False)
app.add_api_route("/admin/api/clear",clear_knowledge_index,methods=["POST"],include_in_schema=False)
app.add_api_route("/admin/api/upload",upload_document,methods=["POST"],status_code=202,include_in_schema=False)
app.add_api_route("/admin/api/ingest-website",ingest_website,methods=["POST"],status_code=202,include_in_schema=False)
app.add_api_route("/admin/api/uploads/{job_id}",upload_status,methods=["GET"],include_in_schema=False)
app.add_api_route("/admin/api/documents",document_versions,methods=["GET"],include_in_schema=False)
app.add_api_route("/admin/api/documents/{key}",delete_knowledge_document,methods=["DELETE"],include_in_schema=False)
app.add_api_route("/admin/api/chat-history",get_sessions,methods=["GET"],include_in_schema=False)
app.add_api_route("/admin/api/chat-history/{session_id}",delete_session,methods=["DELETE"],include_in_schema=False)


# Mount static frontend
frontend_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

def frontend_page(name):
    directory = Path(frontend_dir)
    if bundled_assets_ready():
        html = (directory / name).read_text(encoding="utf-8")
        html = html.replace('<script src="https://cdn.tailwindcss.com"></script>', '<link href="/static/css/tailwind.generated.css" rel="stylesheet">')
        html = html.replace('<script src="https://unpkg.com/lucide@latest"></script>', '<script src="/static/vendor/lucide.js"></script>')
        html = re.sub(r'<script>\s*tailwind\.config\s*=.*?</script>', '', html, flags=re.S)
        html = re.sub(r'<link href="https://fonts\.googleapis\.com/[^"]+" rel="stylesheet">', '', html)
        html = html.replace('</head>', ''.join(f'<link rel="stylesheet" href="/static/vendor/inter/{w}.css">' for w in (300,400,500,600,700)) + '</head>')
        return HTMLResponse(html)
    # Keep unbuilt local development usable; Docker always builds bundled assets.
    return FileResponse(directory / name)

@app.get("/")
def read_root():
    return frontend_page("chat.html")

@app.get("/chat")
def read_chat():
    return frontend_page("chat.html")

@app.get("/documents")
def read_documents():
    return frontend_page("documents.html")

@app.get("/admin", include_in_schema=False)
def admin_redirect():
    return RedirectResponse("/admin/",status_code=307)

@app.get("/admin/", include_in_schema=False)
def admin_page():
    return frontend_page("admin.html")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
