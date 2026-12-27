import os
import asyncio
import secrets
import re
import time
import threading
from pathlib import Path
from functools import lru_cache
from starlette.middleware.gzip import GZipMiddleware
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from pydantic import BaseModel, Field
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, RedirectResponse, Response
from app.api.routes import router, clear_knowledge_index, system_status, upload_document, upload_status, document_versions, delete_knowledge_document, ingest_website, get_sessions, delete_session, knowledge_sources, create_knowledge_source, update_knowledge_source, sync_knowledge_source, delete_knowledge_source, get_chat_history
from app.config import settings
from app.utils.logger import get_logger
from app.core.security import Identity, _current, limiter, audit
from app.core.evaluation import QueryMonitoringMiddleware
from app.core import serverless_state

logger = get_logger(__name__)

_QUERY_CORS_PATHS = frozenset({"/api/v1/query", "/api/v1/query/stream"})
_QUERY_CORS_HEADERS = {"accept": "Accept", "authorization": "Authorization", "content-type": "Content-Type"}


def _query_cors_origin_allowed(origin: str | None) -> bool:
    if not origin or "*" in origin:
        return False
    allowed = {
        value.strip()
        for value in settings.PORTFOLIO_WIDGET_ORIGINS.split(",")
        if value.strip() and "*" not in value
    }
    return origin in allowed


def _vary(response: Response, value: str) -> None:
    existing = [item.strip() for item in response.headers.get("Vary", "").split(",") if item.strip()]
    if value.lower() not in {item.lower() for item in existing}:
        existing.append(value)
    response.headers["Vary"] = ", ".join(existing)


def _add_query_cors_headers(response: Response, origin: str, *, preflight: bool = False, requested_headers: list[str] | None = None) -> None:
    response.headers["Access-Control-Allow-Origin"] = origin
    _vary(response, "Origin")
    if preflight:
        response.headers["Access-Control-Allow-Methods"] = "POST"
        response.headers["Access-Control-Allow-Headers"] = ", ".join(requested_headers or [])
        response.headers["Access-Control-Max-Age"] = "600"
        _vary(response, "Access-Control-Request-Method")
        _vary(response, "Access-Control-Request-Headers")

_PRODUCTION_SECURITY_FLAGS = (
    "SECURITY_REQUIRE_HTTPS", "SECURITY_OFFLINE_LOCK",
    "SECURITY_RATE_LIMIT", "SECURITY_SCAN_UPLOADS", "SECURITY_AUDIT_ENABLED",
    "SECURITY_PROMPT_SCREEN", "SECURITY_PII_MASKING",
)

def bundled_assets_ready():
    if settings.APP_PRODUCTION:
        return production_assets_ready()
    return check_bundled_assets()


@lru_cache(maxsize=1)
def production_assets_ready():
    return check_bundled_assets()


def check_bundled_assets():
    directory=Path(frontend_dir)
    return all((directory/p).is_file() for p in ("css/tailwind.generated.css","vendor/lucide.js","vendor/inter/400.css"))


def validate_production_settings():
    """Fail closed before taking the data lock or starting background workers."""
    if not settings.APP_PRODUCTION:
        return
    errors = []
    for flag in _PRODUCTION_SECURITY_FLAGS:
        if not getattr(settings, flag):
            errors.append(f"{flag} must be true")
    if not bundled_assets_ready():
        errors.append("Required bundled frontend assets are missing from frontend/css or frontend/vendor")
    if settings.APP_SERVERLESS:
        if not settings.TURSO_DATABASE_URL.startswith(("libsql://", "https://")) or not settings.TURSO_AUTH_TOKEN:
            errors.append("TURSO_DATABASE_URL and TURSO_AUTH_TOKEN are required")
        if len(settings.CRON_SECRET) < 32:
            errors.append("CRON_SECRET must contain at least 32 characters")
        if len(settings.APP_ADMIN_PASSWORD.strip()) < 16:
            errors.append("APP_ADMIN_PASSWORD must contain at least 16 characters")
        if settings.SECURITY_VAULT_FILE or settings.PERF_LOCAL_EMBEDDING_PATH:
            errors.append("Use environment secrets and remote embeddings on Vercel")
    if errors:
        raise RuntimeError("Production configuration invalid: " + "; ".join(errors))


def initialize_storage():
    """Use the configured persistent volume without copying private seed data."""
    settings.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    settings.DB_DIR.mkdir(parents=True, exist_ok=True)

def prewarm_retrieval():
    from app.api.routes import get_retriever

    retriever=get_retriever()
    retriever.vector_store.architecture_snapshot()


async def prewarm_query_stack():
    """Prepare independent query services concurrently once the app can serve."""
    from app.api.routes import get_chat_history, get_generator

    async def warm(name, initialize):
        started = time.perf_counter()
        try:
            await asyncio.to_thread(initialize)
            logger.info("%s warm-up complete in %.3fs", name, time.perf_counter() - started)
        except Exception as exc:
            logger.warning("%s warm-up unavailable (%s); requests can retry", name, type(exc).__name__)

    await asyncio.gather(
        warm("Retrieval", prewarm_retrieval),
        warm("Generation", get_generator),
        warm("Chat history", get_chat_history),
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_production_settings()
    initialize_storage()
    if settings.APP_SERVERLESS:
        try:
            yield
        finally:
            from app.api.routes import close_tts_stream_client
            await close_tts_stream_client()
        return
    from contextlib import nullcontext
    from app.core.security_crypto import offline_lock
    lock=offline_lock(settings.DB_DIR) if settings.SECURITY_OFFLINE_LOCK else nullcontext()
    with lock:
        async with run_workers(app):
            warmup = (
                asyncio.create_task(prewarm_query_stack(), name="rag-warmup")
                if settings.PERF_PREWARM_QUERY_STACK else None
            )
            try:
                yield
            finally:
                # A thread can keep using the database after its awaiter is
                # cancelled. Let it finish before releasing the storage lock.
                if warmup is not None:
                    await warmup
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
    if settings.APP_SERVERLESS:
        return serverless_state.valid_session(token)
    now = time.time()
    with _ADMIN_SESSIONS_LOCK:
        exp = _ADMIN_SESSIONS.get(token)
        if not exp or exp < now:
            _ADMIN_SESSIONS.pop(token, None)
            return False
        return True

def _create_admin_session() -> str:
    if settings.APP_SERVERLESS:
        return serverless_state.create_session(_ADMIN_SESSION_TTL)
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
    if settings.APP_SERVERLESS:
        serverless_state.revoke_session(token)
        return
    with _ADMIN_SESSIONS_LOCK:
        _ADMIN_SESSIONS.pop(token, None)

def _is_loopback_request(request: Request) -> bool:
    """Recognize direct localhost and explicitly enabled Docker host-loopback traffic."""
    if settings.APP_SERVERLESS or not request.client or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return False
    if any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto")):
        return False
    if request.client.host in {"127.0.0.1", "::1"}:
        return True
    return settings.APP_DOCKER_LOOPBACK and request.client.host == settings.APP_DOCKER_GATEWAY_IP

def client_ip(request: Request) -> str:
    if settings.APP_SERVERLESS and os.getenv("VERCEL") == "1":
        ip = request.headers.get("x-vercel-forwarded-for")
        if ip:
            return ip.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def protect_admin_console(request: Request, call_next):
    if settings.APP_SERVERLESS and os.getenv("VERCEL") == "1":
        # Vercel terminates TLS before dispatching the request to ASGI.
        if request.headers.get("x-forwarded-proto") == "https":
            request.scope["scheme"] = "https"
    path=request.url.path;method=request.method
    origin=request.headers.get("origin")
    is_query_path=path in _QUERY_CORS_PATHS
    query_origin_allowed=is_query_path and _query_cors_origin_allowed(origin)
    requested_method=request.headers.get("access-control-request-method", "").upper()
    is_query_preflight=method=="OPTIONS" and is_query_path and bool(requested_method)
    requested_headers=[]
    allowed_preflight_headers=True
    if is_query_preflight:
        requested_headers=[header.strip().lower() for header in request.headers.get("access-control-request-headers", "").split(",") if header.strip()]
        allowed_preflight_headers=all(header in _QUERY_CORS_HEADERS for header in requested_headers)
        if allowed_preflight_headers:
            requested_headers=[_QUERY_CORS_HEADERS[header] for header in requested_headers]
    query_cors_post=method=="POST" and query_origin_allowed
    query_status_get=method=="GET" and path=="/api/v1/status" and _query_cors_origin_allowed(origin)
    admin_path=path.startswith("/admin/")
    admin_api=path.startswith("/admin/api/")
    private_api=path.startswith("/api/v1/") or admin_api
    remote_protected=private_api or admin_path or path in {"/","/admin","/chat","/reader","/documents"}
    public=path in {"/healthz","/admin","/admin/","/admin/api/login","/admin/api/logout"} or path.startswith("/static/")
    actor=Identity("public","public")
    async def reject(status,detail,event,headers=None):
        await asyncio.to_thread(audit,event,path,status,actor)
        response_headers={"Cache-Control":"no-store",**(headers or {})}
        response=JSONResponse({"detail":detail},status_code=status,headers=response_headers)
        if query_cors_post or query_status_get:
            _add_query_cors_headers(response,origin)
        return response
    loopback=_is_loopback_request(request)
    ip = client_ip(request)
    # Keep remote application and Admin traffic encrypted, even if production
    # mode was accidentally left disabled.
    if remote_protected and not loopback:
        if request.url.scheme != "https":
            return await reject(426,"HTTPS is required for remote protected access","tls_required")
    if private_api and not loopback:
        missing_flags=[flag for flag in _PRODUCTION_SECURITY_FLAGS if not getattr(settings,flag)]
        if missing_flags:
            return await reject(503,"Remote API access is disabled until required security settings are enabled: " + ", ".join(missing_flags),"remote_security_denied")
    # Only static assets may be fetched directly. HTML is always served by
    # the page routes so authentication, bundled assets and CSP cannot be bypassed.
    if path.startswith("/static/") and (len(path.split("/"))<4 or path.split("/")[2] not in {"css","js","vendor"} or path.lower().endswith((".html",".htm"))):
        return await reject(404,"Static resource not found","static_denied")
    if (settings.SECURITY_REQUIRE_HTTPS and not loopback and request.url.scheme=="https"
        and path=="/" and not bundled_assets_ready()):
        return await reject(503,"Remote pages require the bundled frontend assets in frontend/css and frontend/vendor.","assets_required")
    if not public and admin_path:
        if not loopback and request.url.scheme!="https":
            return await reject(426,"HTTPS is required for remote access","tls_required")
        admin_password=settings.APP_ADMIN_PASSWORD
        if loopback and not settings.APP_PRODUCTION:
            admin_password=admin_password or "adminpass"
        elif len(admin_password.strip())<16 or admin_password=="adminpass":
            return await reject(503,"Remote admin access requires a strong APP_ADMIN_PASSWORD.","admin_disabled")
        admin_authenticated = await asyncio.to_thread(_valid_admin_session, request.cookies.get("rag_admin_session"))
        if not admin_authenticated:
            return await reject(401,"Admin authentication required","auth_denied")
        actor=Identity(settings.APP_ADMIN_USERNAME,"admin")
    # Keep document and source management behind the Admin Console even though
    # ordinary app pages and APIs are public.
    if (path in {"/api/v1/upload", "/api/v1/ingest-website"} and method=="POST"):
        return await reject(403,"File and website indexing are only available through the Admin Console.","admin_only_denied")
    if path.startswith("/api/v1/knowledge/documents/") and method=="DELETE":
        return await reject(403,"File deletion is only available through the Admin Console.","admin_only_denied")
    if path=="/api/v1/knowledge/sources" and method in {"POST","PUT","DELETE"}:
        return await reject(403,"Website and source management are only available through the Admin Console.","admin_only_denied")
    if path.startswith("/api/v1/knowledge/sources/") and method in {"POST","PUT","DELETE"}:
        return await reject(403,"Website and source management are only available through the Admin Console.","admin_only_denied")
    if path.startswith("/api/v1/uploads/") and method=="GET":
        return await reject(403,"Upload status is only available through the Admin Console.","admin_only_denied")
    if path=="/api/v1/sessions" or path.startswith("/api/v1/sessions/"):
        return await reject(403,"Chat history is only available through the Admin Console.","admin_only_denied")
    cross_origin=(request.headers.get("sec-fetch-site")=="cross-site" or (origin and origin!=f"{request.url.scheme}://{request.url.netloc}"))
    if (cross_origin and (private_api or (not public and method not in {"GET","HEAD","OPTIONS"}))
        and not query_cors_post and not query_status_get and not is_query_preflight):
        return await reject(403,"Cross-origin request denied","csrf_denied")
    if not public:
        if settings.SECURITY_RATE_LIMIT and private_api:
            category="query" if path in {"/api/v1/query","/api/v1/query/stream","/api/v1/query/stream/attachments"} else "upload" if path in {"/api/v1/upload","/api/v1/ingest-website","/admin/api/upload","/admin/api/ingest-website"} else "api"
            limit={"query":settings.SECURITY_QUERY_PER_MINUTE,"upload":settings.SECURITY_UPLOAD_PER_MINUTE,"api":settings.SECURITY_API_PER_MINUTE}[category]
            key=(ip,actor.name,actor.role,category) if actor.role=="public" else (actor.name,actor.role,category)
            wait = await asyncio.to_thread(serverless_state.check_rate, key, limit, 60) if settings.APP_SERVERLESS else limiter.check(key, limit, 60)
            if wait:return await reject(429,"Request rate limit exceeded","rate_limited",{"Retry-After":str(wait)})
        if is_query_preflight and (not query_origin_allowed or requested_method!="POST" or not allowed_preflight_headers):
            return await reject(403,"Cross-origin request denied","csrf_denied")
    if method in {"POST","PUT"} and private_api:
        try:length=int(request.headers.get("content-length","-1"))
        except ValueError:length=-1
        if length<0:return await reject(411,"Content-Length required","length_required")
        limit=settings.MAX_UPLOAD_BYTES+65536 if path in {"/api/v1/upload","/admin/api/upload","/api/v1/query/stream/attachments"} else 512*1024
        if length>limit:return await reject(413,"Request exceeds size limit","size_denied")
    token=_current.set(actor)
    try:
        if is_query_preflight:
            response=Response(status_code=204)
        else:
            response=await call_next(request)
        if is_query_preflight and response.status_code==204:
            _add_query_cors_headers(response,origin,preflight=True,requested_headers=requested_headers)
        elif query_cors_post or query_status_get:
            _add_query_cors_headers(response,origin)
        if not public:
            response.headers["Cache-Control"]="no-store"
            if private_api:
                await asyncio.to_thread(audit, "request", path, response.status_code, actor)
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
async def healthz():
    return {"status": "running"}

class FrontendCompressionMiddleware:
    def __init__(self, app):
        self.app = app
        self.compressed = GZipMiddleware(app, minimum_size=1024, compresslevel=4)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        is_frontend = path.startswith("/static/") or path in {"/", "/chat", "/documents", "/admin/"}
        if is_frontend and not any(name == b"range" for name, _ in scope["headers"]):
            await self.compressed(scope, receive, send)
        else:
            await self.app(scope, receive, send)


app.add_middleware(FrontendCompressionMiddleware)
app.include_router(router, prefix="/api/v1")


@app.get("/api/cron/{job}", include_in_schema=False)
def scheduled_job(job: str, request: Request):
    if not settings.APP_SERVERLESS or job not in {"uploads", "sources"}:
        raise HTTPException(404, "Job not found")
    if request.url.scheme != "https":
        raise HTTPException(426, "HTTPS is required")
    authorization = request.headers.get("Authorization", "").encode()
    if not settings.CRON_SECRET or not secrets.compare_digest(
        authorization, f"Bearer {settings.CRON_SECRET}".encode()
    ):
        raise HTTPException(401, "Invalid scheduler credentials")

    if job == "uploads":
        from app.api.routes import queued_ingestion
        from app.core.job_queue import JobQueue, run_job

        serverless_state.prune_rates()
        queue = JobQueue()
        queue.recover_expired()
        deadline = time.monotonic() + 40
        processed = 0
        while processed < 10 and time.monotonic() < deadline and run_job(queue, queued_ingestion):
            processed += 1
        return {"processed": bool(processed)}

    from app.api.routes import get_vector_store
    from app.core.knowledge import KnowledgeRegistry
    from app.core.knowledge_sync import sync_claimed

    try:
        with serverless_state.knowledge_writer():
            registry = KnowledgeRegistry()
            claimed = registry.claim(include_scheduled=settings.KNOWLEDGE_SYNC_ENABLED)
            if claimed is not None:
                sync_claimed(registry, claimed, get_vector_store)
            return {"processed": claimed is not None}
    except serverless_state.KnowledgeBusy:
        return {"processed": False}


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
    ip = client_ip(request)
    if settings.SECURITY_RATE_LIMIT:
        check = serverless_state.check_rate if settings.APP_SERVERLESS else limiter.check
        wait = check(("auth", ip), settings.SECURITY_AUTH_PER_MINUTE, 60)
        if wait:
            return JSONResponse({"detail":"Authentication rate limit exceeded"},status_code=429,headers={"Cache-Control":"no-store","Retry-After":str(wait)})
    valid=(secrets.compare_digest(req.username.encode(),settings.APP_ADMIN_USERNAME.encode()) and
           secrets.compare_digest(req.password.encode(),admin_password.encode()))
    if not valid:
        audit("auth_denied","/admin/api/login",401,Identity("anonymous","anonymous"))
        return JSONResponse({"detail":"Invalid admin username or password"},status_code=401,headers={"Cache-Control":"no-store"})
    token=_create_admin_session()
    audit("admin_login","/admin/api/login",200,Identity(settings.APP_ADMIN_USERNAME,"admin"))
    response=JSONResponse({"authenticated":True},headers={"Cache-Control":"no-store"})
    response.set_cookie("rag_admin_session",token,httponly=True,samesite="lax",secure=(request.url.scheme=="https"),path="/admin/",max_age=_ADMIN_SESSION_TTL)
    return response

@app.post("/admin/api/logout", include_in_schema=False)
def admin_logout(request: Request):
    _revoke_admin_session(request.cookies.get("rag_admin_session"))
    response=JSONResponse({"authenticated":False},headers={"Cache-Control":"no-store"})
    response.delete_cookie("rag_admin_session",path="/admin/")
    return response

@app.get("/admin/api/notifications", include_in_schema=False)
def admin_notifications(limit:int=50):
    if not 1<=limit<=100:raise HTTPException(400,"Notification limit must be between 1 and 100")
    return get_chat_history().list_admin_notifications(limit)

@app.put("/admin/api/notifications/{notification_id}/read", include_in_schema=False)
def mark_admin_notification_read(notification_id:int):
    if not get_chat_history().mark_admin_notification_read(notification_id):raise HTTPException(404,"Unread notification not found")
    return {"read":True}

@app.put("/admin/api/notifications/read-all", include_in_schema=False)
def mark_all_admin_notifications_read():
    return {"updated":get_chat_history().mark_all_admin_notifications_read()}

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
app.add_api_route("/admin/api/knowledge-sources",knowledge_sources,methods=["GET"],include_in_schema=False)
app.add_api_route("/admin/api/knowledge-sources",create_knowledge_source,methods=["POST"],status_code=201,include_in_schema=False)
app.add_api_route("/admin/api/knowledge-sources/{source_id}",update_knowledge_source,methods=["PUT"],include_in_schema=False)
app.add_api_route("/admin/api/knowledge-sources/{source_id}/sync",sync_knowledge_source,methods=["POST"],status_code=202,include_in_schema=False)
app.add_api_route("/admin/api/knowledge-sources/{source_id}",delete_knowledge_source,methods=["DELETE"],include_in_schema=False)


# Mount static frontend
frontend_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")


class FrontendStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 206, 304):
            response.headers["Cache-Control"] = "public, max-age=3600" if path.endswith(
                (".woff", ".woff2")
            ) else "public, no-cache"
        return response


app.mount("/static", FrontendStaticFiles(directory=frontend_dir), name="static")


def frontend_page(name):
    if settings.APP_PRODUCTION:
        return HTMLResponse(render_production_page(name))
    return render_frontend_page(name)


@lru_cache(maxsize=3)
def render_production_page(name):
    return render_frontend_page(name).body


def render_frontend_page(name):
    directory = Path(frontend_dir)
    if bundled_assets_ready():
        html = (directory / name).read_text(encoding="utf-8")
        html = html.replace('<script src="https://cdn.tailwindcss.com"></script>', '<link href="/static/css/tailwind.generated.css" rel="stylesheet">')
        html = html.replace('<script src="https://unpkg.com/lucide@latest"></script>', '<script defer src="/static/vendor/lucide.js"></script>')
        html = re.sub(r'<script>\s*tailwind\.config\s*=.*?</script>', '', html, flags=re.S)
        html = re.sub(r'<link href="https://fonts\.googleapis\.com/[^"]+" rel="stylesheet">', '', html)
        html = html.replace('</head>', ''.join(f'<link rel="stylesheet" href="/static/vendor/inter/{w}.css">' for w in (300,400,500,600,700)) + '</head>')
        if settings.APP_SERVERLESS:
            limit = f'<meta name="rag-upload-limit" content="{settings.MAX_UPLOAD_BYTES}">'
            html = html.replace("</head>", limit + "</head>")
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
    uvicorn.run(app, host="127.0.0.1", port=8000)
