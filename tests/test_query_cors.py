import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.api import routes
from app.config import settings
from app.main import app


PRODUCTION_ORIGINS = "https://www.asimhusain.me,https://asimhusain.me"


class QueryCorsTests(unittest.TestCase):
    def setUp(self):
        self.origins_patch = patch.object(settings, "PORTFOLIO_WIDGET_ORIGINS", PRODUCTION_ORIGINS)
        self.origins_patch.start()
        self.security_patches = [
            patch.object(settings, name, True)
            for name in (
                "SECURITY_REQUIRE_HTTPS",
                "SECURITY_OFFLINE_LOCK",
                "SECURITY_RATE_LIMIT",
                "SECURITY_SCAN_UPLOADS",
                "SECURITY_AUDIT_ENABLED",
                "SECURITY_PROMPT_SCREEN",
                "SECURITY_PII_MASKING",
            )
        ]
        for setting_patch in self.security_patches:
            setting_patch.start()
        self.client = TestClient(app, base_url="https://rag.example")

    def tearDown(self):
        self.client.close()
        for setting_patch in reversed(self.security_patches):
            setting_patch.stop()
        self.origins_patch.stop()

    def test_query_json_post_accepts_each_configured_production_origin(self):
        for origin in PRODUCTION_ORIGINS.split(","):
            with self.subTest(origin=origin):
                response = self.client.post(
                    "/api/v1/query",
                    json={},
                    headers={"Origin": origin, "Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.headers["access-control-allow-origin"], origin)
                self.assertEqual(response.headers["content-type"].split(";", 1)[0], "application/json")

    def test_unapproved_origin_cannot_post_to_query(self):
        response = self.client.post(
            "/api/v1/query",
            json={},
            headers={"Origin": "https://unapproved.example", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("access-control-allow-origin", response.headers)

    def test_allowed_query_preflight_is_scoped_to_both_query_paths(self):
        for path in ("/api/v1/query", "/api/v1/query/stream"):
            with self.subTest(path=path):
                response = self.client.options(
                    path,
                    headers={
                        "Origin": "https://www.asimhusain.me",
                        "Access-Control-Request-Method": "POST",
                        "Access-Control-Request-Headers": "content-type",
                    },
                )
                self.assertEqual(response.status_code, 204)
                self.assertEqual(response.headers["access-control-allow-origin"], "https://www.asimhusain.me")
                self.assertEqual(response.headers["access-control-allow-methods"], "POST")
                self.assertEqual(response.headers["access-control-allow-headers"], "Content-Type")

    def test_unapproved_preflight_and_other_cross_origin_api_post_are_denied(self):
        preflight = self.client.options(
            "/api/v1/query/stream",
            headers={
                "Origin": "https://unapproved.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(preflight.status_code, 403)
        self.assertNotIn("access-control-allow-origin", preflight.headers)

        other_api = self.client.post(
            "/api/v1/tts/stream",
            json={},
            headers={"Origin": "https://www.asimhusain.me", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(other_api.status_code, 403)
        self.assertNotIn("access-control-allow-origin", other_api.headers)

        status_store = SimpleNamespace(
            count=lambda: 65,
            active_store="pinecone",
            embeddings=SimpleNamespace(model="test-embedding"),
        )
        with patch.object(routes, "get_vector_store", return_value=status_store):
            cross_origin_read = self.client.get(
                "/api/v1/status",
                headers={"Origin": "https://www.asimhusain.me", "Sec-Fetch-Site": "cross-site"},
            )
        self.assertEqual(cross_origin_read.status_code, 200)
        self.assertEqual(cross_origin_read.headers["access-control-allow-origin"], "https://www.asimhusain.me")

        unapproved_status_read = self.client.get(
            "/api/v1/status",
            headers={"Origin": "https://unapproved.example", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(unapproved_status_read.status_code, 403)
        self.assertNotIn("access-control-allow-origin", unapproved_status_read.headers)

        other_api_read = self.client.get(
            "/api/v1/sessions",
            headers={"Origin": "https://www.asimhusain.me", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(other_api_read.status_code, 403)
        self.assertNotIn("access-control-allow-origin", other_api_read.headers)

    def test_stream_post_returns_sse_with_cors_headers(self):
        async def fake_stream(_request):
            async def events():
                yield 'data: {"type":"token","content":"ok"}\n\n'

            return StreamingResponse(events(), media_type="text/event-stream")

        with patch.object(routes, "_query_system_stream_response", fake_stream):
            with self.client.stream(
                "POST",
                "/api/v1/query/stream",
                json={"query": "hello"},
                headers={"Origin": "https://asimhusain.me", "Sec-Fetch-Site": "cross-site"},
            ) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"].split(";", 1)[0], "text/event-stream")
                self.assertEqual(response.headers["access-control-allow-origin"], "https://asimhusain.me")
                self.assertIn(b'"type":"token"', b"".join(response.iter_bytes()))

    def test_localhost_and_loopback_origins_remain_distinct(self):
        with patch.object(
            settings,
            "PORTFOLIO_WIDGET_ORIGINS",
            PRODUCTION_ORIGINS + ",http://127.0.0.1:5500",
        ):
            status_store = SimpleNamespace(
                count=lambda: 65,
                active_store="pinecone",
                embeddings=SimpleNamespace(model="test-embedding"),
            )
            with patch.object(routes, "get_vector_store", return_value=status_store):
                local_status = self.client.get(
                    "/api/v1/status",
                    headers={"Origin": "http://127.0.0.1:5500", "Sec-Fetch-Site": "cross-site"},
                )
            self.assertEqual(local_status.status_code, 200)
            self.assertEqual(local_status.headers["access-control-allow-origin"], "http://127.0.0.1:5500")

            allowed = self.client.post(
                "/api/v1/query",
                json={},
                headers={"Origin": "http://127.0.0.1:5500", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(allowed.status_code, 422)
            self.assertEqual(allowed.headers["access-control-allow-origin"], "http://127.0.0.1:5500")

            localhost = self.client.post(
                "/api/v1/query",
                json={},
                headers={"Origin": "http://localhost:5500", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(localhost.status_code, 403)
            self.assertNotIn("access-control-allow-origin", localhost.headers)


if __name__ == "__main__":
    unittest.main()
