import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.api import routes
from app.config import settings
from app.core.hybrid_retrieval import HybridIndex
from app.core.job_queue import JobQueue
from app.core.pinecone_store import PineconeVectorStore
from app.main import app


def local_client():
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))


class PerformanceTests(unittest.TestCase):
    def test_page_is_available_during_upload_queue_recovery(self):
        started, release, finished = Event(), Event(), Event()

        def recover():
            started.set()
            release.wait(5)
            finished.set()

        with (
            TemporaryDirectory() as data,
            patch.multiple(settings, DB_DIR=Path(data), PERF_PREWARM_QUERY_STACK=False,
                           PERF_PERSISTENT_JOBS=True, KNOWLEDGE_SYNC_ENABLED=False,
                           SECURITY_OFFLINE_LOCK=False, APP_PRODUCTION=False),
            patch("app.main.initialize_storage"),
            patch.object(JobQueue, "recover", side_effect=recover) as recovery,
            local_client() as client,
        ):
            try:
                self.assertTrue(started.wait(2))
                self.assertIn("<title>RAG Pipeline</title>", client.get("/").text)
                self.assertIn("<title>Knowledge Base · RAG Pipeline</title>", client.get("/documents").text)
                self.assertIn("<title>Admin · RAG Pipeline</title>", client.get("/admin/").text)
                self.assertFalse(finished.is_set())
            finally:
                release.set()
        recovery.assert_called_once()
        self.assertTrue(finished.is_set())

    def test_page_is_available_during_retrieval_warmup(self):
        started, release, finished = Event(), Event(), Event()

        def warm_retrieval():
            started.set()
            release.wait(5)
            finished.set()

        with (
            patch.multiple(settings, PERF_PREWARM_QUERY_STACK=True, PERF_PERSISTENT_JOBS=False,
                           KNOWLEDGE_SYNC_ENABLED=False, SECURITY_OFFLINE_LOCK=False, APP_PRODUCTION=False),
            patch("app.main.initialize_storage"),
            patch("app.main.prewarm_retrieval", side_effect=warm_retrieval),
            patch("app.main.get_chat_history"),
            patch.object(routes, "get_generator"),
            local_client() as client,
        ):
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/healthz").status_code, 200)
                self.assertFalse(finished.is_set())
            finally:
                release.set()
        self.assertTrue(finished.is_set())

    def test_asset_cache_and_range(self):
        client = local_client()
        page = client.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(page.headers["content-encoding"], "gzip")
        self.assertIn("/static/vendor/inter/inter.css", page.text)
        path = "/static/css/style.css"
        asset = client.get(path, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(asset.headers["content-encoding"], "gzip")
        self.assertEqual(client.get(path, headers={"If-None-Match": asset.headers["etag"]}).status_code, 304)
        part = client.get(path, headers={"Range": "bytes=0-2047", "Accept-Encoding": "gzip"})
        self.assertEqual(part.status_code, 206)
        self.assertNotIn("content-encoding", part.headers)
        self.assertEqual(part.content, asset.content[:2048])

    def test_stream_bypasses_compression(self):
        text = "data: " + "x" * 2048 + "\n\n"
        stream = StreamingResponse(iter([text]), media_type="text/event-stream")
        with patch.object(routes, "_query_system_stream_response", return_value=stream):
            result = local_client().post("/api/v1/query/stream", json={"query": "Help"},
                                         headers={"Accept-Encoding": "gzip"})
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("content-encoding", result.headers)
        self.assertEqual(result.text, text)

    def test_parallel_snapshot_matches_serial_store(self):
        ids = [str(i) for i in range(275)]

        class Index:
            def fetch(self, ids, namespace):
                return SimpleNamespace(vectors={
                    key: SimpleNamespace(metadata={"page_content": f"text {key}"},
                                         values=[1.0, float(key)])
                    for key in reversed(ids)
                })

        store = PineconeVectorStore.__new__(PineconeVectorStore)
        store.index = Index()
        store.namespace = "test"
        with patch.object(store, "_all_ids", return_value=ids):
            parallel = HybridIndex.from_store(store)
            serial = HybridIndex.from_store(SimpleNamespace(count=store.count, get=store.get))
        self.assertEqual(list(parallel.records), ids)
        self.assertEqual(parallel.postings, serial.postings)
        self.assertEqual(parallel.current_ids, serial.current_ids)
        for key in ids:
            self.assertEqual(parallel.records[key].doc, serial.records[key].doc)
            self.assertEqual(parallel.records[key].vector.tolist(), serial.records[key].vector.tolist())

    def test_existing_pinecone_index_uses_validated_host(self):
        with patch("pinecone.Pinecone") as factory:
            client = factory.return_value
            client.indexes.describe.return_value = SimpleNamespace(
                dimension=2, metric="cosine", host="test.svc.pinecone.io"
            )
            PineconeVectorStore("test-key", "test", "test", 2)
        client.indexes.describe.assert_called_once_with("test")
        client.index.assert_called_once_with(host="test.svc.pinecone.io")
        client.index.return_value.describe_index_stats.assert_not_called()
