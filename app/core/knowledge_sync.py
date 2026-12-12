"""Explicit read-only synchronization of configured source files and SQLite tables."""
import csv
import hashlib
import io
import json
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path, PurePosixPath
from urllib.parse import quote
import httpx
from app.config import settings
from app.core.security import scan_file, provider_observed
from app.core.knowledge import KnowledgeRegistry, KnowledgeError
from app.core.document_processor import DocumentProcessor, profile_document
from app.core.multimodal import SUPPORTED
from app.utils.logger import get_logger

logger=get_logger(__name__)


def approved_databases():
    try:raw=json.loads(settings.KNOWLEDGE_SQLITE_SOURCES)
    except (TypeError,ValueError):return {}
    if not isinstance(raw,dict):return {}
    return {name:v for name,v in raw.items() if isinstance(name,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,50}",name)
            and isinstance(v,dict) and set(v)=={"path","table"} and isinstance(v["path"],str) and isinstance(v["table"],str)
            and v["path"] and v["table"] and len(v["table"])<=200 and "\x00" not in v["table"]}


def file_name(name):
    if not name or len(name)>200 or any(c in name for c in "\\/:\x00") or name in {".",".."} or Path(name).suffix.lower() not in SUPPORTED:
        raise KnowledgeError("Provide a supported filename without directory separators.")
    return name


def validate_source(kind,config):
    if not isinstance(config,dict) or any(not isinstance(v,str) or len(v)>1000 for v in config.values()):raise KnowledgeError("Invalid source configuration.")
    if kind=="github":
        if set(config)-{"repository","path","ref"} or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}",config.get("repository","")):raise KnowledgeError("Use owner/repository.")
        if any(part in {".",".."} for part in config["repository"].split("/")):raise KnowledgeError("Invalid repository.")
        path=config.get("path","")
        if not path or any(p in {"",".",".."} for p in path.split("/")) or "\\" in path:raise KnowledgeError("Use an exact repository file path.")
        file_name(PurePosixPath(path).name)
        ref=config.get("ref","")
        if ref and not re.fullmatch(r"[A-Za-z0-9_./-]{1,200}",ref):raise KnowledgeError("Invalid branch, tag or commit.")
        return {"repository":config["repository"],"path":path,"ref":ref}
    if kind=="google_drive":
        if set(config)!={"file_id","filename"} or not re.fullmatch(r"[A-Za-z0-9_-]{5,200}",config["file_id"]):raise KnowledgeError("Use a Drive file ID and supported filename.")
        return {"file_id":config["file_id"],"filename":file_name(config["filename"])}
    if kind=="sqlite":
        if set(config)!={"source"} or config["source"] not in approved_databases():raise KnowledgeError("Choose a server-configured SQLite source.")
        return config
    raise KnowledgeError("Unknown source type.")


def limited_get(client,url,headers=None,params=None,limit=None):
    limit=limit or settings.MAX_UPLOAD_BYTES
    with client.stream("GET",url,headers=headers,params=params) as r:
        r.raise_for_status()
        data=bytearray();deadline=time.monotonic()+60
        for part in r.iter_bytes():
            if time.monotonic()>deadline:raise KnowledgeError("Source download timed out.")
            data.extend(part)
            if len(data)>limit:raise KnowledgeError("Source exceeds the permitted download size.")
    return bytes(data)


def github_file(config):
    owner_repo=config["repository"];path=config["path"]
    headers={"Accept":"application/vnd.github.raw+json","X-GitHub-Api-Version":"2022-11-28"}
    if settings.KNOWLEDGE_GITHUB_TOKEN.strip():headers["Authorization"]="Bearer "+settings.KNOWLEDGE_GITHUB_TOKEN.strip()
    with httpx.Client(timeout=20,follow_redirects=False,trust_env=False) as client:
        data=limited_get(client,"https://api.github.com/repos/"+owner_repo+"/contents/"+quote(path,safe="/"),headers,
                         {"ref":config["ref"]} if config["ref"] else None)
    ref=config["ref"] or "HEAD"
    return data,PurePosixPath(path).name,"https://github.com/"+owner_repo+"/blob/"+quote(ref,safe="")+"/"+quote(path,safe="/")


def drive_token(client):
    if settings.KNOWLEDGE_GOOGLE_REFRESH_TOKEN and settings.KNOWLEDGE_GOOGLE_CLIENT_ID and settings.KNOWLEDGE_GOOGLE_CLIENT_SECRET:
        response=client.post("https://oauth2.googleapis.com/token",data={"grant_type":"refresh_token","refresh_token":settings.KNOWLEDGE_GOOGLE_REFRESH_TOKEN,
                            "client_id":settings.KNOWLEDGE_GOOGLE_CLIENT_ID,"client_secret":settings.KNOWLEDGE_GOOGLE_CLIENT_SECRET})
        response.raise_for_status()
        token=response.json().get("access_token")
        if not isinstance(token,str) or not token:raise KnowledgeError("Google token refresh failed.")
        return token
    token=settings.KNOWLEDGE_GOOGLE_DRIVE_TOKEN.strip()
    if not token:raise KnowledgeError("Configure a read-only Google Drive OAuth token or refresh credentials.")
    return token


def google_file(config):
    key=config["file_id"];filename=config["filename"]
    url="https://www.googleapis.com/drive/v3/files/"+key
    with httpx.Client(timeout=20,follow_redirects=False,trust_env=False) as client:
        headers={"Authorization":"Bearer "+drive_token(client)}
        metadata=json.loads(limited_get(client,url,headers,{"fields":"id,name,mimeType,trashed"},100_000))
        if metadata.get("trashed"):raise KnowledgeError("Drive file is in trash.")
        mime=metadata.get("mimeType","");ext=Path(filename).suffix.lower()
        exports={"application/vnd.google-apps.document":{".txt":"text/plain",".docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
                 "application/vnd.google-apps.spreadsheet":{".csv":"text/csv",".xlsx":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
                 "application/vnd.google-apps.presentation":{".pptx":"application/vnd.openxmlformats-officedocument.presentationml.presentation"}}
        if mime.startswith("application/vnd.google-apps."):
            export=exports.get(mime,{}).get(ext)
            if not export:raise KnowledgeError("Choose a compatible Google Workspace export filename.")
            data=limited_get(client,url+"/export",headers,{"mimeType":export})
        else:
            # A configured local filename determines parser; refuse mismatched known extension.
            original=Path(metadata.get("name","")).suffix.lower()
            if original and original!=ext:raise KnowledgeError("Drive filename extension differs from configured filename.")
            data=limited_get(client,url,headers,{"alt":"media"})
    return data,filename,"https://drive.google.com/open?id="+key


def sqlite_file(config):
    approved=approved_databases().get(config["source"])
    if not approved:raise KnowledgeError("SQLite source no longer configured.")
    path=Path(approved["path"]).expanduser().resolve(strict=True)
    if not path.is_file():raise KnowledgeError("SQLite source is not a file.")
    table=approved["table"]
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():raise KnowledgeError("Configured SQLite table does not exist.")
        # No arbitrary SQL or user-provided identifiers; the table is owner-configured.
        cur=con.execute('SELECT * FROM "'+table.replace('"','""')+'" LIMIT ?', (settings.KNOWLEDGE_SQLITE_MAX_ROWS+1,))
        cols=[d[0] for d in cur.description]
        if len(cols)>200:raise KnowledgeError("SQLite table exceeds column limit.")
        buf=io.StringIO();writer=csv.writer(buf);writer.writerow(cols)
        for i,row in enumerate(cur):
            if i>=settings.KNOWLEDGE_SQLITE_MAX_ROWS:raise KnowledgeError("SQLite source exceeds row limit; no partial export indexed.")
            if any(isinstance(v,bytes) for v in row):raise KnowledgeError("SQLite BLOB columns are not supported.")
            writer.writerow(row)
            if buf.tell()>settings.MAX_UPLOAD_BYTES:raise KnowledgeError("SQLite export exceeds byte limit.")
        data=buf.getvalue().encode("utf-8")
        if len(data)>settings.MAX_UPLOAD_BYTES:raise KnowledgeError("SQLite export exceeds byte limit.")
    return data,config["source"]+".csv",""


def load_source(row):
    config=validate_source(row["kind"],row["config"])
    return {"github":github_file,"google_drive":google_file,"sqlite":sqlite_file}[row["kind"]](config)


def sync_claimed(registry,row,store_factory):
    try:
        start=time.monotonic()
        service={"github":"github","google_drive":"google_drive","sqlite":"sqlite_source"}.get(row["kind"],"connector")
        try:
            data,filename,origin=load_source(row)
        except Exception:
            provider_observed(service,False,time.monotonic()-start)
            raise
        provider_observed(service,True,time.monotonic()-start)
        if not data:raise KnowledgeError("Source returned no content.")
        checksum=hashlib.sha256(data).hexdigest()
        store=store_factory()
        # A successful prior check does not imply document remains indexed.
        if checksum==row.get("checksum") and any(d.get("document_id")==row.get("document_id") and d.get("status")=="current" for d in store.list_document_versions()):
            registry.finish(row["id"],True,"No content changes",row["document_id"],checksum)
            return
        processor=DocumentProcessor()
        with tempfile.TemporaryDirectory(dir=settings.UPLOAD_DIR) as directory:
            path=Path(directory)/filename
            path.write_bytes(data)
            scan_file(path,filename)
            ext=path.suffix.lower()
            extracted=processor.extract_text_content(str(path)) if ext in {".pdf",".docx",".txt"} else processor.extract_text_content(str(path),filename)
            profile=profile_document(extracted,filename,row.get("category"))
            if origin:profile["source_url"]=origin
            result=store.ingest_document(processor,extracted,filename,row.get("category"),None,profile,
                        knowledge_base_id=row["base_id"],folder=row["folder"],sync_source_id=row["id"])
        registry.finish(row["id"],True,("No extracted content changes; version " if result.get("duplicate") else "Indexed version ")+str(result["version"]),result["document_id"],checksum)
    except KnowledgeError as exc:
        registry.finish(row["id"],False,str(exc))
    except Exception as exc:
        logger.warning("Knowledge source sync failed (%s)",type(exc).__name__)
        registry.finish(row["id"],False,"Source or indexing unavailable; verify configuration and service credentials.")


def sync_loop(stop,store_factory):
    while not stop.is_set():
        try:
            registry=KnowledgeRegistry()
            row=registry.claim()
            if row:
                sync_claimed(registry,row,store_factory)
                continue
        except Exception as exc:logger.warning("Knowledge scheduler failed (%s)",type(exc).__name__)
        stop.wait(settings.KNOWLEDGE_SYNC_POLL_SECONDS)


def start_scheduler(store_factory):
    stop=threading.Event()
    worker=threading.Thread(target=sync_loop,args=(stop,store_factory),daemon=True,name="knowledge-sync")
    worker.start()
    return stop,worker
