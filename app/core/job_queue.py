"""Durable SQLite upload queue; one local app worker, atomic claims and bounded backlog."""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from app.config import settings
from app.core.security_crypto import seal_payload, unseal_payload
from app.utils.logger import get_logger

logger = get_logger(__name__)
_recovery_lock = threading.Lock()
_recovered_paths = set()

class QueueFull(RuntimeError):pass

class JobQueue:
    def __init__(self,path=None):
        self.path=str(path or settings.DB_DIR/"upload_jobs.db")
        with self.connect() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS upload_jobs(
                id TEXT PRIMARY KEY,state TEXT NOT NULL,payload TEXT,result TEXT,
                created REAL NOT NULL,updated REAL NOT NULL)""")
            con.execute("CREATE INDEX IF NOT EXISTS upload_jobs_state ON upload_jobs(state,created)")
    @contextmanager
    def connect(self):
        con=sqlite3.connect(self.path,timeout=10)
        con.row_factory=sqlite3.Row
        try:
            with con:yield con
        finally:con.close()
    def enqueue(self,job,payload):
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT count(*) FROM upload_jobs WHERE state IN ('queued','indexing')").fetchone()[0]>=settings.PERF_JOB_MAX_PENDING:
                raise QueueFull("Upload queue full; retry after pending jobs complete.")
            now=time.time()
            con.execute("INSERT INTO upload_jobs VALUES(?,?,?,?,?,?)",(job,"queued",seal_payload(json.dumps(payload,ensure_ascii=False),settings.SECURITY_VAULT_KEY),None,now,now))
    def claim(self,job=None):
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row=con.execute("SELECT id,payload FROM upload_jobs WHERE state='queued' "+("AND id=? " if job else "")+"ORDER BY created LIMIT 1",(job,) if job else ()).fetchone()
            if row is None:return None
            # Preserve single indexing writer, even with concurrent requests.
            if con.execute("SELECT 1 FROM upload_jobs WHERE state='indexing' LIMIT 1").fetchone():return None
            con.execute("UPDATE upload_jobs SET state='indexing',updated=? WHERE id=?",(time.time(),row["id"]))
            return row["id"],json.loads(unseal_payload(row["payload"],settings.SECURITY_VAULT_KEY))
    def finish(self,job,status,details):
        with self.connect() as con:
            con.execute("UPDATE upload_jobs SET state=?,payload=NULL,result=?,updated=? WHERE id=? AND state='indexing'",(status,json.dumps(details,default=str,ensure_ascii=False),time.time(),job))
            con.execute("""DELETE FROM upload_jobs WHERE state IN ('indexed','failed') AND id NOT IN
                (SELECT id FROM upload_jobs WHERE state IN ('indexed','failed') ORDER BY updated DESC LIMIT 200)""")
    def recover(self):
        # Called once at startup; deployment is single-process, not multi-worker.
        with self.connect() as con:con.execute("UPDATE upload_jobs SET state='queued',updated=? WHERE state='indexing'",(time.time(),))
    def status(self,job):
        with self.connect() as con:row=con.execute("SELECT state,result FROM upload_jobs WHERE id=?",(job,)).fetchone()
        return {"status":row["state"],**json.loads(row["result"] or "{}")} if row else None
    def stats(self):
        with self.connect() as con:rows=con.execute("SELECT state,count(*) FROM upload_jobs GROUP BY state").fetchall()
        return {r[0]:r[1] for r in rows}

def run_job(queue,handler,job=None):
    # The polling worker and the eager upload task share the same recovery gate.
    # Never reset an indexing row after either path has started processing jobs.
    with _recovery_lock:
        if queue.path not in _recovered_paths:
            queue.recover()
            _recovered_paths.add(queue.path)
    claimed=queue.claim(job)
    if claimed is None:return False
    key,payload=claimed
    try:
        result=handler(payload)
        queue.finish(key,"indexed",result)
    except Exception:
        queue.finish(key,"failed",{"detail":"Indexing failed. Please retry after checking the backend."})
    return True

def start_queue(handler):
    with _recovery_lock:
        _recovered_paths.discard(str(settings.DB_DIR / "upload_jobs.db"))
    stop=threading.Event()
    def worker():
        queue = None
        while not stop.is_set():
            try:
                if queue is None:
                    queue = JobQueue()
                if run_job(queue,handler):continue
            except Exception as exc:
                logger.warning("Upload queue unavailable (%s); retrying", type(exc).__name__)
            stop.wait(settings.PERF_JOB_POLL_SECONDS)
    thread=threading.Thread(target=worker,name="durable-upload",daemon=True)
    thread.start()
    return stop,thread
