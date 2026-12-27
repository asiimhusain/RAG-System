"""Shared sessions, rate limits and knowledge writer coordination."""

import contextlib
import hashlib
import json
import math
import secrets
import threading
import time
from functools import lru_cache

from app.config import settings
from app.core.database import connect


_SCHEMA_LOCK = threading.Lock()


@contextlib.contextmanager
def connection():
    with contextlib.closing(connect(settings.DB_DIR / "serverless.db")) as con, con:
        yield con


@lru_cache(maxsize=1)
def initialize():
    with connection() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS serverless_sessions(token_hash TEXT PRIMARY KEY, expires REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS serverless_session_expiry ON serverless_sessions(expires);
        CREATE TABLE IF NOT EXISTS serverless_rate_limits(key TEXT PRIMARY KEY, expires REAL NOT NULL, requests INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS serverless_rate_expiry ON serverless_rate_limits(expires);
        CREATE TABLE IF NOT EXISTS serverless_knowledge_writer(id INTEGER PRIMARY KEY, token TEXT, expires REAL NOT NULL, revision INTEGER NOT NULL);
        INSERT OR IGNORE INTO serverless_knowledge_writer VALUES (1,NULL,0,0);
        """)


@contextlib.contextmanager
def database():
    with _SCHEMA_LOCK:
        initialize()
    with connection() as con:
        yield con


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def valid_session(token):
    with database() as con:
        return con.execute(
            "SELECT 1 FROM serverless_sessions WHERE token_hash=? AND expires>?",
            (token_hash(token), time.time()),
        ).fetchone() is not None


def create_session(ttl):
    now = time.time()
    token = secrets.token_urlsafe(32)
    with database() as con:
        con.execute("DELETE FROM serverless_sessions WHERE expires<=?", (now,))
        con.execute("INSERT INTO serverless_sessions VALUES(?,?)", (token_hash(token), now + ttl))
    return token


def revoke_session(token):
    with database() as con:
        con.execute("DELETE FROM serverless_sessions WHERE token_hash=?", (token_hash(token),))


def check_rate(key, limit, window):
    now = time.time()
    key = token_hash(json.dumps(key))
    with database() as con:
        row = con.execute("""
            INSERT INTO serverless_rate_limits VALUES (?,?,1)
            ON CONFLICT(key) DO UPDATE SET
                requests=CASE WHEN expires<=? THEN 1 ELSE requests+1 END,
                expires=CASE WHEN expires<=? THEN excluded.expires ELSE expires END
            WHERE expires<=? OR requests<?
            RETURNING expires
            """, (key, now + window, now, now, now, limit)).fetchone()
        if row is not None:
            return 0
        expires = con.execute("SELECT expires FROM serverless_rate_limits WHERE key=?", (key,)).fetchone()
        return max(1, math.ceil(expires[0] - now)) if expires else 1


def prune_rates():
    with database() as con:
        con.execute("DELETE FROM serverless_rate_limits WHERE expires<=?", (time.time(),))


class KnowledgeBusy(RuntimeError):
    pass


@contextlib.contextmanager
def knowledge_writer():
    if not settings.APP_SERVERLESS:
        yield
        return
    token = secrets.token_urlsafe(24)
    now = time.time()
    with database() as con:
        # Must outlast the function's configured 300-second maximum duration.
        acquired = con.execute("""
            UPDATE serverless_knowledge_writer SET token=?,expires=?,revision=revision+1
            WHERE id=1 AND expires<=? RETURNING revision
            """, (token, now + 330, now)).fetchone()
    if acquired is None:
        raise KnowledgeBusy("Another knowledge operation is in progress. Retry shortly.")
    try:
        yield
    finally:
        with database() as con:
            con.execute("""
                UPDATE serverless_knowledge_writer SET token=NULL,expires=0,revision=revision+1
                WHERE id=1 AND token=?
                """, (token,))


def knowledge_revision():
    with database() as con:
        revision, active = con.execute(
            "SELECT revision, expires>? FROM serverless_knowledge_writer WHERE id=1", (time.time(),)
        ).fetchone()
        return revision, bool(active)
