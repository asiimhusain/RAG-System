import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.api import routes
from app.config import settings
from app.core.hybrid_retrieval import HybridIndex
from app.core.pinecone_store import PineconeVectorStore
from app.core.vector_store import VectorStoreManager, get_local_embeddings
from app.main import app


class StartupTests(unittest.TestCase):
    def test_page_is_served_before_retrieval_warmup_completes(self):
        retrieval_started = Event()
        release_retrieval = Event()
        retrieval_finished = Event()
        generation_ready = Event()
        history_ready = Event()

        def slow_retrieval():
            retrieval_started.set()
            release_retrieval.wait(timeout=5)
            retrieval_finished.set()

        with (
            patch.object(settings, "PERF_PREWARM_QUERY_STACK", True),
            patch.object(settings, "PERF_PERSISTENT_JOBS", False),
            patch.object(settings, "KNOWLEDGE_SYNC_ENABLED", False),
            patch.object(settings, "SECURITY_OFFLINE_LOCK", False),
            patch.object(settings, "APP_PRODUCTION", False),
            patch("app.main.initialize_storage"),
            patch("app.main.prewarm_retrieval", side_effect=slow_retrieval) as retrieval,
            patch.object(routes, "get_generator", side_effect=generation_ready.set),
            patch.object(routes, "get_chat_history", side_effect=history_ready.set),
            TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234)) as client,
        ):
            try:
                self.assertTrue(retrieval_started.wait(timeout=2))
                self.assertTrue(generation_ready.wait(timeout=2))
                self.assertTrue(history_ready.wait(timeout=2))
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/healthz").status_code, 200)
                self.assertFalse(retrieval_finished.is_set())
                retrieval.assert_called_once()
            finally:
                release_retrieval.set()


class FrontendTransferTests(unittest.TestCase):
    def test_page_and_assets_are_compressed_and_static_revalidates(self):
        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
        page = client.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["content-encoding"], "gzip")
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn('defer src="/static/vendor/lucide.js"', page.text)

        path = "/static/css/style.css"
        stylesheet = client.get(path, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(stylesheet.headers["content-encoding"], "gzip")
        self.assertEqual(stylesheet.headers["cache-control"], "public, no-cache")
        unchanged = client.get(path, headers={"If-None-Match": stylesheet.headers["etag"]})
        self.assertEqual(unchanged.status_code, 304)
        self.assertEqual(unchanged.content, b"")
        partial = client.get(path, headers={"Range": "bytes=0-2047", "Accept-Encoding": "gzip"})
        self.assertEqual(partial.status_code, 206)
        self.assertNotIn("content-encoding", partial.headers)
        self.assertEqual(partial.content, stylesheet.content[:2048])

    def test_stream_bypasses_compression(self):
        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
        event = "data: " + "x" * 2048 + "\n\n"
        response = StreamingResponse(iter([event]), media_type="text/event-stream")
        with patch.object(routes, "_query_system_stream_response", return_value=response):
            result = client.post("/api/v1/query/stream", json={"query": "Help"},
                                 headers={"Accept-Encoding": "gzip"})
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("content-encoding", result.headers)
        self.assertEqual(result.text, event)


class SnapshotTests(unittest.TestCase):
    def test_local_encoder_is_reused_after_vector_connection_failure(self):
        self.addCleanup(get_local_embeddings.cache_clear)
        with (
            patch.object(settings, "PERF_LOCAL_EMBEDDING_PATH", "test-model"),
            patch("app.core.vector_store.LocalEmbeddings") as model,
            patch("app.core.vector_store.PineconeVectorStore", side_effect=[TimeoutError, object()]),
        ):
            model.return_value.model = "local-test"
            model.return_value.encoder.get_sentence_embedding_dimension.return_value = 2
            with self.assertRaises(TimeoutError):
                VectorStoreManager()
            manager = VectorStoreManager()
        model.assert_called_once_with("test-model")
        self.assertIs(manager.embeddings, model.return_value)

    def test_existing_index_uses_validated_host_without_stats_request(self):
        with patch("pinecone.Pinecone") as pinecone:
            client = pinecone.return_value
            client.indexes.describe.return_value = SimpleNamespace(
                dimension=2, metric="cosine", host="test.svc.pinecone.io"
            )
            PineconeVectorStore("test-key", "test", "test", 2)
        client.indexes.describe.assert_called_once_with("test")
        client.index.assert_called_once_with(host="test.svc.pinecone.io")
        client.index.return_value.describe_index_stats.assert_not_called()
        client.create_index.assert_not_called()

    def test_snapshot_matches_serial_order_and_values(self):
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
