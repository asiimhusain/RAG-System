"""Persistent knowledge organization and bounded, evidence-backed catalog diagnostics."""
from __future__ import annotations
import sqlite3
import json
import uuid
import re
import time
from datetime import datetime, timezone, date
from contextlib import contextmanager
from collections import defaultdict, Counter
from itertools import combinations

from app.config import settings
from app.core.database import connect
from app.core.document_catalog import scope_metadata, catalog_key
from app.core.architectures import source_entities
from app.core.grounding import concepts, local_conflicts
from app.core.memory import SENSITIVE


class KnowledgeError(ValueError):pass


def clean_name(value):
    value=" ".join(value.split()).strip()
    if not value or len(value)>100 or any(c in value for c in "\\/\x00") or value in {".",".."}:raise KnowledgeError("Invalid name.")
    return value


def clean_folder(value):
    if not value:return ""
    if len(value)>200:raise KnowledgeError("Folder path too long.")
    parts=value.split("/")
    if len(parts)>8:raise KnowledgeError("Folder hierarchy too deep.")
    return "/".join(clean_name(part) for part in parts)


class KnowledgeRegistry:
    def __init__(self,path=None):
        self.path=str(path or settings.DB_DIR/"knowledge.db")
        with self.connect() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS knowledge_bases(id TEXT PRIMARY KEY,name TEXT NOT NULL COLLATE NOCASE UNIQUE,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            INSERT OR IGNORE INTO knowledge_bases(id,name) VALUES('default','Default knowledge base');
            CREATE TABLE IF NOT EXISTS knowledge_folders(base_id TEXT NOT NULL REFERENCES knowledge_bases(id),path TEXT NOT NULL,
                PRIMARY KEY(base_id,path));
            CREATE TABLE IF NOT EXISTS knowledge_sources(
                id TEXT PRIMARY KEY,base_id TEXT NOT NULL REFERENCES knowledge_bases(id),folder TEXT NOT NULL,
                name TEXT NOT NULL,kind TEXT NOT NULL,config TEXT NOT NULL,category TEXT,
                interval_minutes INTEGER NOT NULL,enabled INTEGER NOT NULL DEFAULT 0,
                next_run REAL,started_at REAL,last_checked REAL,last_success REAL,
                status TEXT NOT NULL DEFAULT 'ready',detail TEXT,document_id TEXT,checksum TEXT,run_count INTEGER NOT NULL DEFAULT 0
            );
            """)

    @contextmanager
    def connect(self):
        con=connect(self.path,timeout=10)
        con.row_factory=sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        try:
            with con:yield con
        finally:con.close()

    def bases(self):
        with self.connect() as con:
            rows=[dict(r) for r in con.execute("SELECT * FROM knowledge_bases ORDER BY id!='default',name")]
            folders=con.execute("SELECT base_id,path FROM knowledge_folders ORDER BY path").fetchall()
        for row in rows:row["folders"]=[f["path"] for f in folders if f["base_id"]==row["id"]]
        return rows

    def create_base(self,name):
        name=clean_name(name);key=uuid.uuid4().hex
        try:
            with self.connect() as con:con.execute("INSERT INTO knowledge_bases(id,name) VALUES(?,?)",(key,name))
        except sqlite3.IntegrityError:raise KnowledgeError("Knowledge base name already exists.")
        return {"id":key,"name":name,"folders":[]}

    def rename_base(self,key,name):
        name=clean_name(name)
        try:
            with self.connect() as con:
                if con.execute("UPDATE knowledge_bases SET name=? WHERE id=?",(name,key)).rowcount!=1:raise KnowledgeError("Unknown knowledge base.")
        except sqlite3.IntegrityError:raise KnowledgeError("Knowledge base name already exists.")
        return {"id":key,"name":name}

    def validate_scope(self,base,folder=""):
        folder=clean_folder(folder)
        with self.connect() as con:
            if not con.execute("SELECT 1 FROM knowledge_bases WHERE id=?",(base,)).fetchone():raise KnowledgeError("Unknown knowledge base.")
            if folder and not con.execute("SELECT 1 FROM knowledge_folders WHERE base_id=? AND path=?",(base,folder)).fetchone():raise KnowledgeError("Unknown folder.")
        return base,folder

    def create_folder(self,base,path):
        path=clean_folder(path)
        if not path:raise KnowledgeError("Folder is required.")
        self.validate_scope(base)
        parts=path.split("/")
        with self.connect() as con:
            for i in range(1,len(parts)+1):con.execute("INSERT OR IGNORE INTO knowledge_folders VALUES(?,?)",(base,"/".join(parts[:i])))
        return {"knowledge_base_id":base,"folder":path}

    def sources(self):
        with self.connect() as con:return [self.public_source(r) for r in con.execute("SELECT * FROM knowledge_sources ORDER BY name,id")]

    @staticmethod
    def public_source(row):
        result=dict(row)
        result["enabled"]=bool(result["enabled"])
        result["config"]=json.loads(result["config"])
        return result

    def source(self,key):
        with self.connect() as con:
            row=con.execute("SELECT * FROM knowledge_sources WHERE id=?",(key,)).fetchone()
            return self.public_source(row) if row else None

    def add_source(self,base,folder,name,kind,config,category,interval,enabled):
        base,folder=self.validate_scope(base,folder);name=clean_name(name);key=uuid.uuid4().hex
        with self.connect() as con:
            con.execute("""INSERT INTO knowledge_sources(id,base_id,folder,name,kind,config,category,interval_minutes,enabled,next_run)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",(key,base,folder,name,kind,json.dumps(config),category,interval,int(enabled),time.time() if enabled else None))
        return self.source(key)

    def set_schedule(self,key,enabled,interval):
        with self.connect() as con:
            if con.execute("UPDATE knowledge_sources SET enabled=?,interval_minutes=?,next_run=CASE WHEN status='queued' THEN next_run ELSE ? END WHERE id=?",
                           (int(enabled),interval,time.time() if enabled else None,key)).rowcount!=1:raise KnowledgeError("Unknown source.")
        return self.source(key)

    def pause_sources_for_reset(self):
        # Prevent scheduled synchronization from silently restoring cleared documents.
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT 1 FROM knowledge_sources WHERE status IN ('queued','running') LIMIT 1").fetchone():
                raise KnowledgeError("Wait for active source synchronization to finish before clearing.")
            return con.execute("UPDATE knowledge_sources SET enabled=0,next_run=NULL,document_id=NULL,checksum=NULL").rowcount

    def delete_source(self,key):
        with self.connect() as con:
            row=con.execute("SELECT status FROM knowledge_sources WHERE id=?",(key,)).fetchone()
            if not row:raise KnowledgeError("Unknown source.")
            if row["status"]=="running":raise KnowledgeError("Wait for the active synchronization to finish.")
            con.execute("DELETE FROM knowledge_sources WHERE id=?",(key,))

    def request_sync(self,key):
        with self.connect() as con:
            result = con.execute(
                "UPDATE knowledge_sources SET status='queued',next_run=?,detail=NULL WHERE id=? AND status NOT IN ('queued','running')",
                (time.time(),key),
            )
            return result.rowcount == 1

    def claim(self,key=None,now=None,*,include_scheduled=True):
        now=time.time() if now is None else now
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            # A killed process must not leave sources permanently stuck.
            if settings.APP_SERVERLESS:
                con.execute("UPDATE knowledge_sources SET status='queued',detail='Interrupted sync',started_at=NULL,next_run=? WHERE status='running' AND started_at<?",(now,now-1800))
            else:
                con.execute("UPDATE knowledge_sources SET status='failed',detail='Interrupted sync',started_at=NULL WHERE status='running' AND started_at<?",(now-1800,))
            if key:
                row=con.execute("SELECT * FROM knowledge_sources WHERE id=? AND status!='running' AND (? OR status='queued')",(key,int(include_scheduled))).fetchone()
            else:
                row=con.execute("SELECT * FROM knowledge_sources WHERE (status='queued' OR (? AND enabled=1)) AND status!='running' AND next_run<=? ORDER BY next_run LIMIT 1",(int(include_scheduled),now)).fetchone()
            if not row:return None
            con.execute("UPDATE knowledge_sources SET status='running',started_at=?,detail=NULL WHERE id=?",(now,row["id"]))
            return self.public_source(row)

    def finish(self,key,success,detail,document_id=None,checksum=None,now=None):
        now=time.time() if now is None else now
        with self.connect() as con:
            con.execute("""UPDATE knowledge_sources SET status=?,detail=?,started_at=NULL,last_checked=?,
                last_success=CASE WHEN ? THEN ? ELSE last_success END,
                document_id=CASE WHEN ? THEN ? ELSE document_id END,
                checksum=CASE WHEN ? THEN ? ELSE checksum END,run_count=run_count+1,
                next_run=CASE WHEN enabled=1 THEN ?+interval_minutes*60 ELSE NULL END WHERE id=?""",
                ("synced" if success else "failed",detail[:300],now,int(success),now,int(success),document_id,int(success),checksum,now,key))


def freshness(entry,now=None):
    today=now or datetime.now(timezone.utc).date()
    value=entry.get("document_date")
    try:
        day=datetime.strptime(str(value),"%Y%m%d").date()
        age=(today-day).days
        return {"status":"future" if age<0 else "stale" if age>settings.KNOWLEDGE_FRESHNESS_DAYS else "recent","age_days":age,"basis":"document effective date"}
    except (ValueError,TypeError):
        return {"status":"unknown","age_days":None,"basis":"no effective date; indexing time is not publication date"}


def quality_catalog(versions,base=None,folder=None,now=None):
    scoped=[{**v,"freshness":freshness(v,now)} for v in versions if (base is None or v.get("knowledge_base_id","default")==base) and (folder is None or v.get("folder","")==folder)]
    current=[v for v in scoped if v["status"] in {"current","legacy"}]
    hashes=defaultdict(list)
    for v in current:
        if v.get("content_hash"):hashes[v["content_hash"]].append(v)
    duplicates=[{"kind":"exact_hash","documents":[{"catalog_id":v.get("catalog_id"),"source_file":v["source_file"],"knowledge_base_id":v.get("knowledge_base_id"),"folder":v.get("folder")} for v in group]} for group in hashes.values() if len(group)>1]
    return {"documents":scoped,"counts":dict(Counter(v["status"] for v in scoped)),"freshness":dict(Counter(v["freshness"]["status"] for v in current)),"duplicates":duplicates[:100]}


REL=re.compile(r"\b([A-Z][\w.-]*(?:\s+[A-Z][\w.-]*){0,3})\s+(uses|depends on|requires|contains|connects to|reports to|owns|supports|is part of|is developed by)\s+([A-Z][\w.-]*(?:\s+[A-Z][\w.-]*){0,3})\b")


def inspect_knowledge(records,limit=None):
    limit=limit or settings.KNOWLEDGE_GRAPH_RECORDS
    selected=sorted(records,key=lambda r:r.id)[:limit];nodes=Counter();edges={};conflicts=[];near=[]
    # Bound each passage and graph fanout. Quotes retain original evidence.
    prepared=[]
    for r in selected:
        text=r.doc.page_content[:3000];m=r.doc.metadata;link={"chunk_id":r.id,"source_file":m.get("source_file","Unknown"),"catalog_id":catalog_key(m),"page":m.get("page"),"folder":scope_metadata(m)[1]}
        entities=sorted(source_entities(text))[:10]
        for e in entities:nodes[e]+=1
        for match in REL.finditer(text):
            a,label,b=match.groups();a=a.casefold();b=b.casefold()
            if a==b:continue
            nodes[a]+=1;nodes[b]+=1
            key=(a,label,b)
            edges.setdefault(key,{"source":a,"target":b,"relation":label,"kind":"explicit_pattern","evidence":[]})
            if len(edges[key]["evidence"])<3:edges[key]["evidence"].append({**link,"quote":match.group()})
        for a,b in combinations(entities,2):
            key=(a,"co-mentioned",b)
            if len(edges)>=300 and key not in edges:continue
            edges.setdefault(key,{"source":a,"target":b,"relation":"co-mentioned","kind":"co_occurrence","evidence":[]})
            if len(edges[key]["evidence"])<2:edges[key]["evidence"].append({**link,"quote":text[:280]})
        prepared.append((r,text,link,concepts(text)))
    # Compare only relevant, different current documents (not separate chunks of one family).
    pairs=0
    for (a,ta,la,ca),(b,tb,lb,cb) in combinations(prepared,2):
        if la["catalog_id"]==lb["catalog_id"] or not ca or not cb:continue
        sim=len(ca&cb)/len(ca|cb)
        if sim<.35:continue
        pairs+=1
        if pairs>300:break
        if sim>=.88 and ta!=tb and len(near)<20:near.append({"kind":"possible_near_duplicate","similarity":round(sim,3),"documents":[la,lb]})
        if len(conflicts)<30:
            ad={"content":ta,"metadata":{**a.doc.metadata,"citation_id":a.id}}
            bd={"content":tb,"metadata":{**b.doc.metadata,"citation_id":b.id}}
            for conflict in local_conflicts("",[ad,bd]):
                conflicts.append({"kind":conflict["kind"],"documents":[la,lb],"evidence":conflict["evidence"]})
                if len(conflicts)>=30:break
    ranked=sorted(nodes,key=lambda k:(-nodes[k],k))[:40];chosen=set(ranked)
    links=[e for e in edges.values() if e["source"] in chosen and e["target"] in chosen]
    links.sort(key=lambda e:(e["kind"]!="explicit_pattern",-len(e["evidence"]),e["source"],e["target"]))
    return {"nodes":[{"id":n,"mentions":nodes[n]} for n in ranked],"edges":links[:100],"possible_conflicts":conflicts,"near_duplicates":near,
            "records_scanned":len(selected),"eligible_records":len(records),"truncated":len(records)>len(selected),"comparison_pairs":min(pairs,300),
            "method":"explicit language patterns and shared mentions; relationships and conflicts require human verification"}


def gap_from_analysis(analysis,sources):
    if analysis.get("route")!="documents":return None
    grounding=analysis.get("grounding",{})
    if not sources:reason="no_sources"
    elif grounding.get("status") in {"insufficient_evidence","extractive_fallback","partial_verified"}:reason=grounding["status"]
    elif grounding.get("missing_information"):reason="missing_information"
    else:return None
    return {"reason":reason,"missing_information":[str(x)[:200] for x in grounding.get("missing_information",[])[:5]],
            "query":analysis.get("standalone_query","")[:500]}
