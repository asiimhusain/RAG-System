"""Small helpers for failure-only API key failover on compatible providers."""
from __future__ import annotations

import httpx

from app.config import settings


def _unique(values):
    return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def generation_api_keys():
    return _unique((settings.OPENAI_API_KEY, settings.OPENAI_API_KEY_2))


def embedding_api_keys():
    return _unique((settings.JINA_API_KEY, settings.JINA_API_KEY_2))


def bearer_headers(key):
    return {"Authorization": f"Bearer {key}"} if key else {}


def retryable_provider_failure(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {401, 402, 403, 408, 429, 500, 502, 503, 504}
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError))
