import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

import libsql
from fastapi.testclient import TestClient

from app.api import routes
from app.config import settings
from app.core import serverless_state
from app.core.chat_history import ChatHistoryManager
from app.core.job_queue import JobQueue, run_job
from app.core.knowledge import KnowledgeRegistry
from app.main import app
from scripts.export_vercel_sqlite import export_databases


class ServerlessTests(unittest.TestCase):
    def setUp(self):
        serverless_state.initialize.cache_clear()
        self.addCleanup(serverless_state.initialize.cache_clear)
        directory = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        root = Path(directory)
        open_database = libsql.connect
        self.enterContext(patch("libsql.connect", side_effect=lambda url, **kwargs: open_database(
            str(root / "shared.db"), isolation_level=kwargs.get("isolation_level")
        )))
        self.enterContext(patch.multiple(
            settings, APP_SERVERLESS=True, APP_PRODUCTION=True, APP_ADMIN_PASSWORD="test-strong-admin-password",
            TURSO_DATABASE_URL="libsql://example.invalid", TURSO_AUTH_TOKEN="test-token",
            CRON_SECRET="test-cron-secret-32-characters-or-more", DB_DIR=root, UPLOAD_DIR=root,
        ))
        self.enterContext(patch.object(routes, "_chat_history", None))
        serverless_state.initialize()

    def test_shared_chat_history_and_foreign_keys(self):
        writer = ChatHistoryManager()
        reader = ChatHistoryManager()
        writer.create_session("test-id", "Shared")
        _, answer_id = writer.add_turn("test-id", "Question", "Answer", [], {}, "off")
        self.assertEqual(reader.get_sessions()[0]["title"], "Shared")
        self.assertEqual(reader.get_messages("test-id")[-1]["id"], answer_id)
        writer.delete_session("test-id")
        self.assertEqual(reader.get_messages("test-id"), [])

    def test_jobs_and_source_state_use_shared_database(self):
        queue = JobQueue()
        queue.enqueue("first", {"text": "hello"})
        with serverless_state.knowledge_writer():
            self.assertFalse(run_job(JobQueue(), lambda data: data))
        self.assertTrue(run_job(JobQueue(), lambda data: data))
        self.assertEqual(queue.status("first"), {"status": "indexed", "text": "hello"})
        self.assertEqual(KnowledgeRegistry().bases()[0]["id"], "default")

    def test_manual_sync_is_durable_even_with_periodic_sync_disabled(self):
        registry = KnowledgeRegistry()
        source = registry.add_source("default", "", "Example", "website",
                                     {"url": "https://example.com"}, None, 60, False)
        self.assertTrue(registry.request_sync(source["id"]))
        self.assertFalse(registry.request_sync(source["id"]))
        registry.set_schedule(source["id"], False, 60)
        worker = KnowledgeRegistry()
        self.assertEqual(worker.claim(include_scheduled=False)["id"], source["id"])
        worker.finish(source["id"], True, "Complete")
        self.assertIsNone(registry.claim(source["id"], include_scheduled=False))

    def test_shared_sessions_and_rate_limits(self):
        token = serverless_state.create_session(60)
        self.assertTrue(serverless_state.valid_session(token))
        serverless_state.revoke_session(token)
        self.assertFalse(serverless_state.valid_session(token))
        self.assertEqual(serverless_state.check_rate(("test",), 1, 60), 0)
        self.assertGreater(serverless_state.check_rate(("test",), 1, 60), 0)

    def test_deployed_routes_and_cron_auth(self):
        self.enterContext(patch.dict(os.environ, {"VERCEL": "1"}))
        with TestClient(app, base_url="https://rag.example") as client:
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/static/css/style.css").status_code, 200)
            self.assertEqual(client.get("/static/admin.html").status_code, 404)
            self.assertEqual(client.get("/api/cron/uploads").status_code, 401)
            result = client.get("/api/cron/uploads", headers={"Authorization": "Bearer " + settings.CRON_SECRET})
            self.assertEqual(result.json(), {"processed": False})
            result = client.post("/api/v1/query/stream", json={
                "query": "Calculate 2 + 2", "progress": True, "research_mode": "fast",
            })
            self.assertEqual(result.status_code, 200)
            events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: {")]
            self.assertTrue(any(event["type"] == "token" for event in events))
            session = next(event["session_id"] for event in events if event["type"] == "metadata")
            self.assertEqual(len(ChatHistoryManager().get_messages(session)), 2)
            result = client.post("/admin/api/login", json={
                "username": settings.APP_ADMIN_USERNAME, "password": settings.APP_ADMIN_PASSWORD,
            })
            self.assertEqual(result.status_code, 200)
            self.assertEqual(client.get("/admin/api/chat-history").status_code, 200)
            self.assertEqual(client.post("/admin/api/logout").status_code, 200)
            self.assertEqual(client.get("/admin/api/chat-history").status_code, 401)
        with TestClient(app, base_url="http://rag.example") as client:
            self.assertEqual(client.get("/").status_code, 426)
            self.assertEqual(client.get("/", headers={"X-Forwarded-Proto": "https"}).status_code, 200)


class MigrationTests(unittest.TestCase):
    def test_export_merges_state_without_overwriting_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with closing(sqlite3.connect(root / "chats.db")) as chats, chats:
                chats.executescript("""
                    CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT);
                    INSERT INTO messages VALUES (7,'old');
                    DELETE FROM messages;
                    INSERT INTO messages VALUES (2,'saved');
                    """)
            with closing(sqlite3.connect(root / "knowledge.db")) as knowledge, knowledge:
                knowledge.executescript("""
                    CREATE TABLE sources (id INTEGER PRIMARY KEY, name TEXT);
                    INSERT INTO sources VALUES (1,'source');
                    """)
            output = root / "export.sqlite3"
            self.assertEqual(export_databases(root, output), 2)
            with closing(sqlite3.connect(output)) as exported:
                self.assertEqual(exported.execute("SELECT * FROM messages").fetchone(), (2, "saved"))
                self.assertEqual(exported.execute("SELECT * FROM sources").fetchone(), (1, "source"))
                self.assertEqual(exported.execute("INSERT INTO messages(body) VALUES('new')").lastrowid, 8)
            with self.assertRaises(FileExistsError):
                export_databases(root, output)
