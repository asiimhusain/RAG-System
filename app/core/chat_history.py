import sqlite3
import json
import contextlib
import threading
from datetime import datetime
from typing import List, Dict, Any, Optional
from app.config import settings
from app.core.database import connect
from app.core.memory import preference_from, recall_request, safe_excerpt, SENSITIVE
from app.utils.logger import get_logger

logger = get_logger(__name__)

class ChatHistoryManager:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or str(settings.DB_DIR / "chats.db")
        self._conn = None
        self._lock = threading.RLock()
        self._init_db()

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _get_conn(self):
        if self._conn is None:
            self._conn = connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    @contextlib.contextmanager
    def _connection(self):
        if settings.APP_SERVERLESS:
            with contextlib.closing(connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                yield conn
            return
        with self._lock:
            yield self._get_conn()

    def _init_db(self):
        with self._connection() as conn:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        sources TEXT,
                        query_analysis TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                    )
                """)

                conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages(session_id, id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_created_at ON sessions(created_at DESC)")
                if "query_analysis" not in {row[1] for row in conn.execute("PRAGMA table_info(messages)")}:
                    conn.execute("ALTER TABLE messages ADD COLUMN query_analysis TEXT")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS memory_settings (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1), enabled INTEGER NOT NULL DEFAULT 1,
                        cross_session INTEGER NOT NULL DEFAULT 0
                    );
                    INSERT OR IGNORE INTO memory_settings(singleton) VALUES(1);
                    CREATE TABLE IF NOT EXISTS memory_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
                        source_message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
                        assistant_message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
                        kind TEXT NOT NULL CHECK(kind IN ('episode','preference')),
                        text TEXT NOT NULL, response TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_episode_source ON memory_items(source_message_id) WHERE kind='episode';
                    CREATE INDEX IF NOT EXISTS idx_memory_session ON memory_items(session_id,id);
                    CREATE TABLE IF NOT EXISTS memory_excluded (
                        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS memory_cursor (
                        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                        last_id INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS memory_summaries (
                        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                        summary TEXT NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS response_feedback (
                        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                        helpful INTEGER NOT NULL CHECK(helpful IN (0,1)),
                        reason TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS admin_notifications (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        read_at TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_admin_notifications_created ON admin_notifications(created_at DESC,id DESC);
                    CREATE TABLE IF NOT EXISTS grounding_feedback (
                        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                        band TEXT NOT NULL CHECK(band IN ('high','moderate','low')),
                        correct INTEGER NOT NULL CHECK(correct IN (0,1)),
                        rubric TEXT NOT NULL DEFAULT 'grounding-v1',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS memory_vectors (
                        item_id INTEGER REFERENCES memory_items(id) ON DELETE CASCADE,
                        model TEXT NOT NULL, vector TEXT NOT NULL,
                        PRIMARY KEY(item_id,model)
                    );
                """)
                if "reason" not in {row[1] for row in conn.execute("PRAGMA table_info(response_feedback)")}:
                    conn.execute("ALTER TABLE response_feedback ADD COLUMN reason TEXT")
                if "updated_at" not in {row[1] for row in conn.execute("PRAGMA table_info(response_feedback)")}:
                    conn.execute("ALTER TABLE response_feedback ADD COLUMN updated_at TIMESTAMP")


    def session_exists(self, session_id):
        with self._connection() as conn:
            return conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None

    def create_session(self, session_id: str, title: str) -> dict:
        with self._connection() as conn:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO sessions (id, title) VALUES (?, ?)",
                    (session_id, title)
                )
        return {"id": session_id, "title": title}

    def get_sessions(self) -> List[dict]:
        with self._connection() as conn:
            cursor = conn.execute("SELECT id, title, created_at FROM sessions ORDER BY created_at DESC")
            return [dict(row) for row in cursor.fetchall()]

    def get_messages(self, session_id: str, limit: Optional[int] = None) -> List[dict]:
        with self._connection() as conn:
            sql = "SELECT id, role, content, sources, created_at, query_analysis, (SELECT helpful FROM response_feedback WHERE message_id=messages.id) AS helpful, (SELECT reason FROM response_feedback WHERE message_id=messages.id) AS feedback_reason FROM messages WHERE session_id = ?"
            cursor = conn.execute(sql + (" ORDER BY id DESC LIMIT ?" if limit else " ORDER BY id ASC"), (session_id, limit) if limit else (session_id,))
            rows = cursor.fetchall()
            if limit:
                rows.reverse()
            messages = []
            for row in rows:
                msg = dict(row)
                if msg["sources"]:
                    try:
                        msg["sources"] = json.loads(msg["sources"])
                    except Exception:
                        msg["sources"] = []
                else:
                    msg["sources"] = []
                try:msg["query_analysis"]=json.loads(msg["query_analysis"]) if msg.get("query_analysis") else None
                except (TypeError,ValueError):msg["query_analysis"]=None
                messages.append(msg)
            return messages

    def evaluation_message(self,message_id):
        """Fetch a saved assistant turn with its actual preceding user question."""
        with self._connection() as conn:
            row=conn.execute("SELECT session_id,content,sources,query_analysis FROM messages WHERE id=? AND role='assistant'",(message_id,)).fetchone()
            if row is None:return None
            user=conn.execute("SELECT content FROM messages WHERE session_id=? AND role='user' AND id<? ORDER BY id DESC LIMIT 1",(row["session_id"],message_id)).fetchone()
            if user is None:return None
            try:return {"query":user["content"],"answer":row["content"],
                        "docs":json.loads(row["sources"] or "[]"),"analysis":json.loads(row["query_analysis"] or "{}")}
            except (ValueError,TypeError):return None

    def branch_before(self, session_id, message_id, new_id):
        """Copy only prior turns; retain the original and do not index copied memory."""
        with self._connection() as conn, conn:
            row=conn.execute("SELECT role,content FROM messages WHERE session_id=? AND id=?",(session_id,message_id)).fetchone()
            if row is None or row["role"]!="user":return None
            title=conn.execute("SELECT title FROM sessions WHERE id=?",(session_id,)).fetchone()["title"]
            conn.execute("INSERT INTO sessions(id,title) VALUES(?,?)",(new_id,("Branch: "+title)[:120]))
            prior=conn.execute("SELECT role,content,sources,query_analysis,created_at, EXISTS(SELECT 1 FROM memory_excluded WHERE message_id=messages.id) AS excluded FROM messages WHERE session_id=? AND id<? ORDER BY id",(session_id,message_id)).fetchall()
            last=0
            for item in prior:
                last=conn.execute("INSERT INTO messages(session_id,role,content,sources,query_analysis,created_at) VALUES(?,?,?,?,?,?)",(new_id,*tuple(item)[:5])).lastrowid
                if item["excluded"] or SENSITIVE.search(item["content"]):
                    conn.execute("INSERT INTO memory_excluded(message_id) VALUES(?)",(last,))
            # Copied eligible context remains usable locally but is not re-indexed
            # as new cross-session memory.
            if last:conn.execute("INSERT INTO memory_cursor(session_id,last_id) VALUES(?,?)",(new_id,last))
            return {"session_id":new_id,"query":row["content"],"title":("Branch: "+title)[:120]}

    def set_response_feedback(self, message_id, helpful, reason=None):
        with self._connection() as conn, conn:
            if not conn.execute("SELECT 1 FROM messages WHERE id=? AND role='assistant'",(message_id,)).fetchone():return False
            if helpful:reason=None
            conn.execute("INSERT INTO response_feedback(message_id,helpful,reason,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(message_id) DO UPDATE SET helpful=excluded.helpful,reason=excluded.reason,updated_at=CURRENT_TIMESTAMP",(message_id,int(helpful),reason))
            return True

    def feedback_guidance(self, session_id):
        """Map the latest explicit downvote reason to conservative, session-only query defaults."""
        if not session_id:return {}
        with self._connection() as conn:
            row=conn.execute("""SELECT f.helpful,f.reason FROM response_feedback f
                JOIN messages m ON m.id=f.message_id
                WHERE m.session_id=? AND m.role='assistant' ORDER BY COALESCE(f.updated_at,m.created_at) DESC,m.id DESC LIMIT 1""",(session_id,)).fetchone()
        if not row or row["helpful"] or not row["reason"]:return {}
        adjustments={
            "too_verbose":{"response_style":"concise"},
            "missing_details":{"response_style":"detailed","research_mode":"balanced"},
            "hard_to_understand":{"response_style":"simple"},
            "incorrect":{"research_mode":"balanced"},
            "wrong_sources":{"research_mode":"balanced"},
            "off_topic":{"research_mode":"balanced"},
        }
        result=adjustments.get(row["reason"],{})
        return {"reason":row["reason"],**result} if result else {}

    def add_admin_notification(self, kind, title, message):
        with self._connection() as conn, conn:
            cursor=conn.execute("INSERT INTO admin_notifications(kind,title,message) VALUES(?,?,?)",(kind,title,message))
            conn.execute("DELETE FROM admin_notifications WHERE id NOT IN (SELECT id FROM admin_notifications ORDER BY id DESC LIMIT 300)")
            return cursor.lastrowid

    def list_admin_notifications(self, limit=50):
        limit=max(1,min(int(limit),100))
        with self._connection() as conn:
            rows=conn.execute("SELECT id,kind,title,message,created_at,read_at FROM admin_notifications ORDER BY id DESC LIMIT ?",(limit,)).fetchall()
        return [{"id":row["id"],"kind":row["kind"],"title":row["title"],"message":row["message"],
                 "created_at":str(row["created_at"]),"read":row["read_at"] is not None} for row in rows]

    def mark_admin_notification_read(self, notification_id):
        with self._connection() as conn, conn:
            return conn.execute("UPDATE admin_notifications SET read_at=CURRENT_TIMESTAMP WHERE id=? AND read_at IS NULL",(notification_id,)).rowcount>0

    def mark_all_admin_notifications_read(self):
        with self._connection() as conn, conn:
            return conn.execute("UPDATE admin_notifications SET read_at=CURRENT_TIMESTAMP WHERE read_at IS NULL").rowcount

    def add_message(self, session_id: str, role: str, content: str, sources: Optional[List[dict]] = None) -> dict:
        sources_str = json.dumps(sources) if sources else None
        with self._connection() as conn:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO messages (session_id, role, content, sources) VALUES (?, ?, ?, ?)",
                    (session_id, role, content, sources_str)
                )
                message_id = cursor.lastrowid
        return {
            "id": message_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "sources": sources or []
        }

    def delete_session(self, session_id: str):
        with self._connection() as conn:
            with conn:
                return conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,)).rowcount > 0

    def rename_session(self, session_id: str, title: str):
        with self._connection() as conn:
            with conn:
                return conn.execute("UPDATE sessions SET title = ? WHERE id = ?", (title, session_id)).rowcount > 0


    def add_turn(self, session_id, query, answer, sources, analysis=None, memory_mode="auto"):
        with self._connection() as conn:
            with conn:
                user_id=conn.execute("INSERT INTO messages(session_id,role,content) VALUES(?,'user',?)",(session_id,query)).lastrowid
                assistant_id=conn.execute("INSERT INTO messages(session_id,role,content,sources,query_analysis) VALUES(?,'assistant',?,?,?)",
                    (session_id,answer,json.dumps(sources),json.dumps(analysis) if analysis else None)).lastrowid
                state=conn.execute("SELECT enabled FROM memory_settings WHERE singleton=1").fetchone()
                if not settings.MEMORY_ENABLED or not state["enabled"] or memory_mode=="off" or preference_from(query) or recall_request(query) or SENSITIVE.search(query) or SENSITIVE.search(answer):
                    conn.executemany("INSERT OR IGNORE INTO memory_excluded(message_id) VALUES(?)",[(user_id,),(assistant_id,)])
                else:
                    self._index_session(conn,session_id)
                return user_id,assistant_id

    def memory_settings(self):
        with self._connection() as conn:
            row=conn.execute("SELECT enabled,cross_session FROM memory_settings WHERE singleton=1").fetchone()
            return {"enabled":bool(row["enabled"]),"cross_session":bool(row["cross_session"]),
                    "remote_embeddings":settings.MEMORY_REMOTE_EMBEDDINGS}

    @staticmethod
    def _refresh_summary(conn,session_id):
        rows=conn.execute("SELECT id,text FROM memory_items WHERE session_id=? AND kind='episode' ORDER BY id DESC LIMIT 12",(session_id,)).fetchall()
        summary=[{"id":r["id"],"text":r["text"][:500]} for r in reversed(rows)]
        conn.execute("INSERT INTO memory_summaries(session_id,summary) VALUES(?,?) ON CONFLICT(session_id) DO UPDATE SET summary=excluded.summary,updated_at=CURRENT_TIMESTAMP",(session_id,json.dumps(summary)))

    def _index_session(self,conn,session_id):
        row=conn.execute("SELECT last_id FROM memory_cursor WHERE session_id=?",(session_id,)).fetchone()
        last=row["last_id"] if row else 0
        # Lazily index only this opened conversation, bounded per call.
        rows=conn.execute("""SELECT m.id,m.role,m.content FROM messages m
                     WHERE m.session_id=? AND m.id>? AND NOT EXISTS(SELECT 1 FROM memory_excluded x WHERE x.message_id=m.id)
                     ORDER BY m.id LIMIT 400""",(session_id,last)).fetchall()
        pending=None
        for r in rows:
            if r["role"]=="user":pending=r
            elif r["role"]=="assistant" and pending:
                text=safe_excerpt(pending["content"],1000)
                response=safe_excerpt(r["content"],450)
                if SENSITIVE.search(pending["content"]) or SENSITIVE.search(r["content"]) or preference_from(pending["content"]) or recall_request(pending["content"]):
                    conn.executemany("INSERT OR IGNORE INTO memory_excluded(message_id) VALUES(?)",[(pending["id"],),(r["id"],)])
                elif text and len(text.split())>=2:
                    conn.execute("INSERT OR IGNORE INTO memory_items(session_id,source_message_id,assistant_message_id,kind,text,response) VALUES(?,?,?,'episode',?,?)",
                                 (session_id,pending["id"],r["id"],text,response))
                last=r["id"];pending=None
        if last:
            conn.execute("INSERT INTO memory_cursor(session_id,last_id) VALUES(?,?) ON CONFLICT(session_id) DO UPDATE SET last_id=MAX(last_id,excluded.last_id)",(session_id,last))
        # Retention removes old derived items and their vectors, not raw transcripts.
        old=conn.execute("SELECT id,session_id FROM memory_items WHERE kind='episode' ORDER BY id DESC LIMIT -1 OFFSET ?",(settings.MEMORY_MAX_ITEMS,)).fetchall()
        if old:
            conn.executemany("DELETE FROM memory_items WHERE id=?",[(r["id"],) for r in old])
            for sid in {r["session_id"] for r in old}:
                if sid:self._refresh_summary(conn,sid)
        self._refresh_summary(conn,session_id)

    def _save_preference(self,conn,text,session_id=None,user_id=None,assistant_id=None):
        text=" ".join(text.split())
        if not text or len(text)>500 or SENSITIVE.search(text):raise ValueError("Preference is blank, oversized, or contains secret-like information.")
        found=conn.execute("SELECT id FROM memory_items WHERE kind='preference' AND lower(text)=lower(?)",(text,)).fetchone()
        if found:return found["id"]
        if conn.execute("SELECT count(*) FROM memory_items WHERE kind='preference'").fetchone()[0]>=100:
            raise ValueError("Preference limit reached. Remove an old preference first.")
        return conn.execute("INSERT INTO memory_items(session_id,source_message_id,assistant_message_id,kind,text) VALUES(?,?,?,'preference',?)",
                            (session_id,user_id,assistant_id,text)).lastrowid

    def save_preference(self,text):
        with self._connection() as conn,conn:
            return self._save_preference(conn,text)

    def memory_snapshot(self,session_id,cross_session):
        with self._connection() as conn,conn:
            self._index_session(conn,session_id)
            recent=conn.execute("""SELECT m.id,m.role,m.content FROM messages m WHERE m.session_id=? AND NOT EXISTS
                         (SELECT 1 FROM memory_excluded x WHERE x.message_id=m.id) ORDER BY m.id DESC LIMIT ?""",
                         (session_id,settings.MEMORY_RECENT_MESSAGES)).fetchall()
            if cross_session:
                rows=conn.execute("SELECT * FROM memory_items ORDER BY id DESC LIMIT ?",(settings.MEMORY_MAX_ITEMS+100,)).fetchall()
            else:
                rows=conn.execute("SELECT * FROM memory_items WHERE (session_id=? AND kind='episode') OR kind='preference' ORDER BY id DESC LIMIT ?",(session_id,settings.MEMORY_MAX_ITEMS+100)).fetchall()
            summary=conn.execute("SELECT summary FROM memory_summaries WHERE session_id=?",(session_id,)).fetchone()
            return [dict(r) for r in reversed(recent)],[dict(r) for r in rows],json.loads(summary["summary"]) if summary else []

    def memory_vectors(self,ids,model):
        if not ids:return {}
        with self._connection() as conn:
            rows=conn.execute("SELECT item_id,vector FROM memory_vectors WHERE model=? AND item_id IN ("+",".join("?" for _ in ids)+")",(model,*ids)).fetchall()
            return {r["item_id"]:json.loads(r["vector"]) for r in rows}

    def save_memory_vectors(self,values,model):
        with self._connection() as conn,conn:
            for item_id,vector in values.items():
                if conn.execute("SELECT 1 FROM memory_items WHERE id=?",(item_id,)).fetchone():
                    conn.execute("INSERT OR REPLACE INTO memory_vectors(item_id,model,vector) VALUES(?,?,?)",(item_id,model,json.dumps(vector)))


    def set_grounding_feedback(self,message_id,correct):
        with self._connection() as conn,conn:
            row=conn.execute("SELECT role,query_analysis FROM messages WHERE id=?",(message_id,)).fetchone()
            if not row or row["role"]!="assistant" or not row["query_analysis"]:return False
            try:band=json.loads(row["query_analysis"]).get("grounding",{}).get("confidence")
            except (ValueError,TypeError):return False
            if band not in {"high","moderate","low"}:return False
            conn.execute("INSERT INTO grounding_feedback(message_id,band,correct) VALUES(?,?,?) ON CONFLICT(message_id) DO UPDATE SET correct=excluded.correct,band=excluded.band",
                         (message_id,band,int(correct)))
            return True

    def grounding_calibration(self):
        import math
        with self._connection() as conn:
            rows=conn.execute("SELECT band,count(*) AS n,sum(correct) AS successes FROM grounding_feedback WHERE rubric='grounding-v1' GROUP BY band").fetchall()
        by_band={r["band"]:r for r in rows}
        output={}
        for band in ("high","moderate","low"):
            r=by_band.get(band);n=r["n"] if r else 0
            info={"sample_count":n,"minimum_samples":settings.GROUNDING_CALIBRATION_MIN_SAMPLES,"status":"insufficient_labels"}
            if n>=settings.GROUNDING_CALIBRATION_MIN_SAMPLES:
                p=r["successes"]/n;z=1.96;den=1+z*z/n
                center=(p+z*z/(2*n))/den
                half=z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/den
                info.update(status="user_labeled_observed_rate",observed_correctness=round(p,4),
                            wilson_95_interval=[round(max(0,center-half),4),round(min(1,center+half),4)])
            output[band]=info
        return {"rubric":"grounding-v1","bands":output,"interpretation":"User-labeled observed correctness, not independently validated or representative calibration."}


    def knowledge_gaps(self,base=None):
        from app.core.memory import SENSITIVE
        from collections import Counter
        with self._connection() as conn:
            rows=conn.execute("SELECT query_analysis,created_at FROM messages WHERE role='assistant' AND query_analysis IS NOT NULL ORDER BY id DESC LIMIT 1000").fetchall()
        result={}
        for row in rows:
            try:analysis=json.loads(row["query_analysis"])
            except (ValueError,TypeError):continue
            scope=analysis.get("knowledge_scope",{})
            if base is not None and scope.get("knowledge_base_id")!=base:continue
            gap=analysis.get("knowledge_gap")
            if not gap or not gap.get("query") or SENSITIVE.search(gap["query"]):continue
            key=(gap["query"].casefold(),gap["reason"],scope.get("knowledge_base_id"),scope.get("folder"))
            if key not in result:
                result[key]={**gap,"knowledge_base_id":scope.get("knowledge_base_id"),"folder":scope.get("folder"),"last_seen":row["created_at"],"count":0}
            result[key]["count"]+=1
        return sorted(result.values(),key=lambda x:-x["count"])[:100]
