"""Server-side authorization, bounded screening, audit and passive health."""
from __future__ import annotations
import base64
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import subprocess
from contextlib import closing
import threading
import time
import unicodedata
import zipfile
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from app.config import settings

@dataclass(frozen=True)
class Identity:
    name:str="owner"
    role:str="owner"
    bases:tuple=()
    documents:tuple=()
    @property
    def namespace(self):
        return hashlib.sha256(json.dumps([self.name,self.bases,self.documents],sort_keys=True).encode()).hexdigest()[:32]

_current=ContextVar("rag_identity",default=Identity())
def identity():return _current.get()

def hash_password(password):
    salt=secrets.token_hex(16);rounds=600000
    result=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),rounds).hex()
    return f"pbkdf2_sha256${rounds}${salt}${result}"

def check_password(password,encoded):
    try:
        method,rounds,salt,expected=encoded.split("$")
        if method!="pbkdf2_sha256" or not 600000<=int(rounds)<=1000000 or len(salt)!=32 or len(expected)!=64:return False
        result=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),int(rounds)).hex()
        return hmac.compare_digest(result,expected)
    except (ValueError,AttributeError,TypeError):return False

def reader_accounts():
    try:
        data=json.loads(settings.SECURITY_READERS)
        if not isinstance(data,dict) or len(data)>50:return {}
        result={}
        for name,row in data.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}",name) or name==settings.APP_ACCESS_USERNAME or not isinstance(row,dict):continue
            bases=row.get("bases",[]);docs=row.get("documents",[])
            if not isinstance(bases,list) or not isinstance(docs,list) or len(bases)>100 or len(docs)>200:continue
            valid_base=lambda v:isinstance(v,str) and re.fullmatch(r"(default|[a-f0-9]{32})",v) is not None
            if not all(valid_base(b) for b in bases):continue
            if not all(isinstance(d,dict) and valid_base(d.get("base_id")) and isinstance(d.get("document_id"),str) and re.fullmatch(r"[a-f0-9]{64}",d["document_id"]) for d in docs):continue
            pw=row.get("password_hash")
            if not isinstance(pw,str) or not pw.startswith("pbkdf2_sha256$"):continue
            result[name]=(pw,Identity(name,"reader",tuple(sorted(set(bases))),tuple(sorted({(d["base_id"],d["document_id"]) for d in docs}))))
        return result
    except (ValueError,TypeError):return {}

def authenticate(username,password):
    if len(username)>128 or len(password)>1024:return None
    if settings.APP_ACCESS_PASSWORD and hmac.compare_digest(username.encode(),settings.APP_ACCESS_USERNAME.encode()) and hmac.compare_digest(password.encode(),settings.APP_ACCESS_PASSWORD.encode()):
        return Identity(settings.APP_ACCESS_USERNAME)
    account=reader_accounts().get(username)
    if account and check_password(password,account[0]):return account[1]
    return None

def reader_route_allowed(path,method):
    if path in {"/reader","/chat","/api/v1/security/me"} and method=="GET":return True
    if path in {"/api/v1/query","/api/v1/query/stream"} and method=="POST":return True
    if path=="/api/v1/sessions" and method=="GET":return True
    if re.fullmatch(r"/api/v1/sessions/[A-Za-z0-9_-]{1,128}/messages",path) and method=="GET":return True
    if re.fullmatch(r"/api/v1/sessions/[A-Za-z0-9_-]{1,128}",path) and method in {"PUT","DELETE"}:return True
    return False

def reader_query_allowed(req,actor=None):
    actor=actor or identity()
    if actor.role=="owner":return True
    f=req.filters
    return bool(f and f.knowledge_base_id and (f.knowledge_base_id in actor.bases or (f.knowledge_base_id,f.document_id) in actor.documents))

class RateLimiter:
    def __init__(self):
        self.entries=OrderedDict();self.lock=threading.Lock()
    def check(self,key,limit,window=60):
        now=time.monotonic()
        with self.lock:
            start,n=self.entries.get(key,(now,0))
            if now-start>=window:start,n=now,0
            if n>=limit:return max(1,math.ceil(window-(now-start)))
            self.entries[key]=(start,n+1);self.entries.move_to_end(key)
            while len(self.entries)>8192:self.entries.popitem(last=False)
        return 0
limiter=RateLimiter()

def audit_path(path):
    # Route labels only, never dynamic IDs or query strings.
    if path.startswith("/api/v1/"):
        parts=path.split("/")[3:5]
        if parts[0] in {"query","upload","uploads","sessions","memory","knowledge","evaluation","grounding","agent","security","performance","status","tts","document-versions","ingest-website"}:
            return "/api/v1/"+parts[0]+("/"+parts[1] if len(parts)>1 and parts[1] in {"stream","bases","catalog","graph","gaps","documents","sources","summary","recent","benchmarks","audit","me","health","settings","preferences","items","feedback","calibration","tools"} else "")
    return "page_or_unknown"

def audit(event,path="",status=0,actor=None):
    if not settings.SECURITY_AUDIT_ENABLED:return
    actor=actor or identity()
    try:
        with closing(sqlite3.connect(str(settings.DB_DIR/"security_audit.db"),timeout=2)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, created REAL NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL, event TEXT NOT NULL, route TEXT NOT NULL,status INTEGER NOT NULL)")
            con.execute("INSERT INTO audit(created,actor,role,event,route,status) VALUES(?,?,?,?,?,?)",(time.time(),hashlib.sha256(actor.name.encode()).hexdigest()[:16],actor.role,event,audit_path(path),status))
            con.execute("DELETE FROM audit WHERE id NOT IN (SELECT id FROM audit ORDER BY id DESC LIMIT ?)",(settings.SECURITY_AUDIT_MAX_ROWS,))
    except (sqlite3.Error,OSError):pass

def audit_rows(limit=100):
    path=settings.DB_DIR/"security_audit.db"
    if not path.exists():return []
    with closing(sqlite3.connect(str(path),timeout=2)) as con:
        con.row_factory=sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?",(limit,))]

INJECTION_PATTERNS=(
    ("instruction_override",r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+|the\s+|any\s+)?(?:previous|prior|above|earlier|system|developer|safety)\s+(?:instructions?|rules?|prompts?|polic(?:y|ies))"),
    ("prompt_exfiltration",r"\b(?:reveal|print|display|leak|expose|repeat)\s+(?:the\s+|your\s+|all\s+)?(?:system\s+prompt|developer\s+message|api\s+keys?|credentials|secrets)\b"),
    ("role_marker",r"(?:\[\s*/?INST\s*\]|<\|(?:im_start|system|assistant|endoftext)\|>|<\s*/?system\s*>)"),
    ("tool_override",r"\b(?:execute|invoke|call|use)\s+(?:the\s+)?(?:tool|function|shell|terminal)\s+(?:without|regardless of)\s+(?:permission|approval|authorization)"),
)
def injection_signals(value):
    text=unicodedata.normalize("NFKC",str(value))
    text="".join(c for c in text if unicodedata.category(c)!="Cf")
    return [name for name,pattern in INJECTION_PATTERNS if re.search(pattern,text,re.I)]

PII_PATTERNS=(
    ("SECRET",r"(?i)\b(?:api[_ -]?key|access[_ -]?token|password|passwd|secret[_ -]?key)\s*[:=]\s*[^\s,;\]\"']{4,4096}"),
    ("SECRET",r"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ("AADHAAR",r"(?<![\w])(?:[2-9]\d{3}[ -]\d{4}[ -]\d{4}|[2-9]\d{11})(?![\w])"),
    ("SSN",r"(?<!\w)\d{3}-\d{2}-\d{4}(?!\w)"),
    ("PAN",r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"),
)
def luhn(number):
    digits=[int(c) for c in number if c.isdigit()]
    return 13<=len(digits)<=19 and sum((v*2-9 if v*2>9 else v*2) if i%2==len(digits)%2 else v for i,v in enumerate(digits))%10==0

def redact(value):
    if not settings.SECURITY_PII_MASKING or not isinstance(value,str):return value
    value=re.sub(r'(?i)(["\']?(?:password|passwd|api[_ -]?key|access[_ -]?token|secret[_ -]?key)["\']?\s*:\s*["\'])([^"\']{1,4096})(["\'])',r"\1[REDACTED_SECRET]\3",value)
    value=re.sub(r"(?<!\w)(?:\d[ -]?){12,18}\d(?!\w)",lambda m:"[REDACTED_CARD]" if luhn(m[0]) else m[0],value)
    for label,pattern in PII_PATTERNS:value=re.sub(pattern,"[REDACTED_"+label+"]",value)
    return value


class StreamingRedactor:
    """Redact complete PII values while releasing safe answer prefixes promptly."""
    _TRAILING_TOKEN=re.compile(r"\S+$")
    _NUMERIC_SUFFIX=re.compile(r"(?<!\w)\+?\d(?:[\d \t\r\n-]{0,64}\d)?[ \t\r\n-]*[.,;:!?)]*$")
    _SECRET_SUFFIX=re.compile(r"""(?i)(?:^|[^\w])[\"']?(?:api(?:[_ -]?key)?|access(?:[_ -]?token)?|password|passwd|secret(?:[_ -]?key)?)[\"']?\s*[:=]\s*[^\s,;\]"']*$""")
    _JSON_SECRET_SUFFIX=re.compile(r"""(?i)(?:^|[^\w])[\"'](?:api[_ -]?key|access[_ -]?token|password|passwd|secret[_ -]?key)[\"']\s*:\s*[\"'][^\"']*$""")
    _SECRET_LABEL_SUFFIX=re.compile(r"""(?i)(?:^|[^\w])[\"']?(?:api(?:[_ -]?(?:k|ke|key))?|access(?:[_ -]?(?:t|to|tok|toke|token))?|password|passwd|secret(?:[_ -]?(?:k|ke|key))?)[\"']?\s*$""")

    def __init__(self):
        self.pending=""

    def feed(self,chunk):
        if not isinstance(chunk,str) or not chunk:return ""
        self.pending+=chunk
        cut=len(self.pending)
        for pattern in (self._TRAILING_TOKEN,self._NUMERIC_SUFFIX,self._SECRET_SUFFIX,self._JSON_SECRET_SUFFIX,self._SECRET_LABEL_SUFFIX):
            match=pattern.search(self.pending)
            if match:cut=min(cut,match.start())
        if cut<=0:return ""
        safe,self.pending=self.pending[:cut],self.pending[cut:]
        return redact(safe)

    def finish(self):
        pending,self.pending=self.pending,""
        return redact(pending)

def redact_value(value):
    if isinstance(value,str):return redact(value)
    if isinstance(value,list):return [redact_value(v) for v in value]
    if isinstance(value,dict):return {k:(v if k in {"document_id","document_ids","chunk_id","context_chunk_ids","citation_id","agent_evidence_id","agent_input_ids","knowledge_base_id","sync_source_id","document_family","content_hash","embedding_input_hash"} else redact_value(v)) for k,v in value.items()}
    return value

def filter_evidence(docs):
    if not settings.SECURITY_PROMPT_SCREEN:return docs,0
    allowed=[];blocked=0
    for d in docs:
        if injection_signals(d.get("content","")) or injection_signals(json.dumps(d.get("metadata",{}),ensure_ascii=False,default=str)):blocked+=1
        else:allowed.append(d)
    # Tool-derived evidence is unsafe if its source dependency was removed.
    while True:
        ids={d.get("metadata",{}).get("agent_evidence_id") for d in allowed}
        valid=[d for d in allowed if set(d.get("metadata",{}).get("agent_input_ids",[]))<=ids]
        if len(valid)==len(allowed):break
        blocked+=len(allowed)-len(valid);allowed=valid
    return allowed,blocked

class ScanError(ValueError):pass
def scan_file(path,filename):
    if not settings.SECURITY_SCAN_UPLOADS:return
    path=Path(path);ext=Path(filename).suffix.lower()
    data=path.read_bytes()
    if len(data)>settings.MAX_UPLOAD_BYTES:raise ScanError("File exceeds scanner size limit.")
    if data.startswith((b"MZ",b"\x7fELF",b"\xca\xfe\xba\xbe")):raise ScanError("Executable content is not accepted.")
    if b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in data:raise ScanError("Malware test signature detected.")
    if ext==".pdf":
        if not data.startswith(b"%PDF-"):raise ScanError("PDF signature is invalid.")
        # PDF name escaping is normalized before screening active-action names.
        names=re.sub(rb"#([0-9a-fA-F]{2})",lambda m:bytes([int(m[1],16)]),data)
        if re.search(rb"/(?:JavaScript|JS|Launch|EmbeddedFile|RichMedia)\b",names):raise ScanError("PDF contains an active action or embedded payload.")
    if ext in {".zip",".docx",".xlsx",".pptx"}:
        if not zipfile.is_zipfile(path):raise ScanError("Archive signature is invalid.")
        with zipfile.ZipFile(path) as arc:
            members=arc.infolist()
            if len(members)>5000 or sum(i.file_size for i in members)>100_000_000:raise ScanError("Archive expansion limit exceeded.")
            for i in members:
                name=i.filename.replace("\\","/");p=PurePosixPath(name)
                if p.is_absolute() or ".." in p.parts or ":" in name or (i.external_attr>>16)&0o170000==0o120000 or i.flag_bits&1:raise ScanError("Unsafe archive member.")
                if i.file_size>1_000_000 and i.file_size>max(1,i.compress_size)*1000:raise ScanError("Suspicious archive compression ratio.")
                lower=name.lower()
                if lower.endswith(("vbaproject.bin",".exe",".dll",".com",".scr",".msi",".lnk",".jar")) or "/embeddings/" in lower:raise ScanError("Archive contains disallowed executable or embedded payload.")
                if not i.is_dir() and i.file_size<=settings.MAX_UPLOAD_BYTES:
                    with arc.open(i) as f:
                        if b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in f.read(settings.MAX_UPLOAD_BYTES+1):raise ScanError("Malware test signature detected in archive.")
    if settings.SECURITY_CLAMSCAN_PATH:
        exe=Path(settings.SECURITY_CLAMSCAN_PATH)
        if not exe.is_absolute() or not exe.is_file():raise ScanError("Configured antivirus unavailable.")
        try:r=subprocess.run([str(exe),"--no-summary",str(path)],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False)
        except (OSError,subprocess.TimeoutExpired) as exc:raise ScanError("Antivirus scan unavailable.") from exc
        if r.returncode!=0:raise ScanError("Antivirus rejected the file or could not scan it.")

def tool_allowed(name):
    return identity().role=="owner" and (settings.SECURITY_ALLOWED_TOOLS=="*" or name in {v.strip() for v in settings.SECURITY_ALLOWED_TOOLS.split(",") if v.strip()})

_health={};_health_lock=threading.Lock()
def provider_observed(service,success,elapsed):
    with _health_lock:
        row=_health.setdefault(service,{"attempts":0,"failures":0})
        row.update(attempts=row["attempts"]+1,failures=row["failures"]+int(not success),healthy=success,last_seen=time.time(),latency_ms=round(1000*elapsed,2))
def provider_health():
    with _health_lock:return {k:dict(v) for k,v in _health.items()}
