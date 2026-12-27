"""Pinecone-backed vector storage for the RAG knowledge index."""
from __future__ import annotations

import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from typing import Iterable, List, Optional

from langchain_core.documents import Document


class PineconeVectorStore:
    """Small adapter that keeps Pinecone details out of the RAG pipeline."""

    TEXT_FIELD = "page_content"
    FETCH_BATCH_SIZE = 64
    LIST_CACHE_SECONDS = 10.0

    def __init__(self, api_key: str, index_name: str, namespace: str, dimension: int,
                 cloud: str = "aws", region: str = "us-east-1", create_timeout: int = 180):
        if not api_key:
            raise ValueError("PINECONE_API_KEY is missing. Add it to .env or the deployment secrets.")

        from pinecone import Pinecone, ServerlessSpec
        from pinecone.errors.exceptions import NotFoundError

        self.index_name = index_name
        self.namespace = namespace
        self.dimension = int(dimension)
        self._client = Pinecone(api_key=api_key)
        try:
            description = self._client.indexes.describe(index_name)
        except NotFoundError:
            self._client.create_index(
                name=index_name,
                dimension=self.dimension,
                metric="cosine",
                spec=ServerlessSpec(cloud=cloud, region=region),
                timeout=create_timeout,
            )

            description = self._client.indexes.describe(index_name)
        actual_dimension = getattr(description, "dimension", None)
        actual_metric = getattr(description, "metric", None)
        if actual_dimension != self.dimension:
            raise ValueError(
                f"Pinecone index '{index_name}' has dimension {actual_dimension}; "
                f"the configured embedding model needs {self.dimension}. Use an index with the matching dimension."
            )
        if actual_metric and actual_metric != "cosine":
            raise ValueError(f"Pinecone index '{index_name}' uses '{actual_metric}'; this app requires cosine similarity.")

        self.index = self._client.index(host=description.host)
        self._cache_lock = threading.RLock()
        self._ids_cache: Optional[tuple[float, list[str]]] = None

    @staticmethod
    def _safe_metadata_value(value):
        if value is None:
            return None
        if isinstance(value, (str, bool, int)):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else str(value)
        if hasattr(value, "item"):
            try:
                return PineconeVectorStore._safe_metadata_value(value.item())
            except (TypeError, ValueError):
                pass
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            return list(value)
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return str(value)

    @classmethod
    def _metadata(cls, metadata: Optional[dict], page_content: Optional[str] = None) -> dict:
        result = {}
        for key, value in (metadata or {}).items():
            if not isinstance(key, str) or not key or value is None or key == cls.TEXT_FIELD:
                continue
            result[key] = cls._safe_metadata_value(value)
        if page_content is not None:
            result[cls.TEXT_FIELD] = page_content
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        if len(encoded) > 40_000:
            raise ValueError("Pinecone record metadata exceeds the 40 KB limit.")
        return result

    def _invalidate_ids(self):
        with self._cache_lock:
            self._ids_cache = None

    def invalidate_listing(self):
        self._invalidate_ids()

    def _all_ids(self) -> list[str]:
        now = time.monotonic()
        with self._cache_lock:
            if self._ids_cache is not None and now - self._ids_cache[0] < self.LIST_CACHE_SECONDS:
                return list(self._ids_cache[1])
        ids = []
        for page in self.index.list(namespace=self.namespace):
            if isinstance(page, (list, tuple)):
                ids.extend(str(item) for item in page)
            else:
                vectors = getattr(page, "vectors", None)
                if vectors is not None:
                    ids.extend(str(getattr(item, "id", item)) for item in vectors)
                else:
                    ids.append(str(page))
        with self._cache_lock:
            self._ids_cache = (time.monotonic(), ids)
        return list(ids)

    def _fetch_ids(self, ids: Iterable[str]) -> dict:
        result = {}
        ids = list(ids)
        for start in range(0, len(ids), self.FETCH_BATCH_SIZE):
            batch = ids[start:start + self.FETCH_BATCH_SIZE]
            if not batch:
                continue
            response = self.index.fetch(ids=batch, namespace=self.namespace)
            result.update(response.vectors)
        return result

    def snapshot_batches(self):
        ids = self._all_ids()

        def fetch(offset):
            return self.get(ids=ids[offset:offset + self.FETCH_BATCH_SIZE])

        # Bound concurrent fetches and preserve the original ID order.
        with ThreadPoolExecutor(max_workers=4) as executor:
            window = self.FETCH_BATCH_SIZE * 4
            for start in range(0, len(ids), window):
                offsets = range(start, min(start + window, len(ids)), self.FETCH_BATCH_SIZE)
                yield from executor.map(fetch, offsets)

    def _fetch_filter(self, where: dict) -> dict:
        result = {}
        token = None
        while True:
            page = self.index.fetch_by_metadata(
                filter=where,
                namespace=self.namespace,
                limit=100,
                pagination_token=token,
            )
            result.update(page.vectors)
            pagination = getattr(page, "pagination", None)
            token = getattr(pagination, "next", None) if pagination else None
            if not token:
                break
        return result

    def get(self, ids=None, limit=None, offset=0, include=None, where=None):
        include = set(include or ("documents", "metadatas", "embeddings"))
        if ids is not None:
            ids = list(ids)
            vectors = self._fetch_ids(ids)
            ordered_ids = [record_id for record_id in ids if record_id in vectors]
        elif where:
            vectors = self._fetch_filter(where)
            ordered_ids = list(vectors)
            if offset:
                ordered_ids = ordered_ids[offset:]
            if limit is not None:
                ordered_ids = ordered_ids[:limit]
        else:
            all_ids = self._all_ids()
            selected = all_ids[offset:offset + limit] if limit is not None else all_ids[offset:]
            vectors = self._fetch_ids(selected)
            ordered_ids = [record_id for record_id in selected if record_id in vectors]

        documents, metadatas, embeddings = [], [], []
        for record_id in ordered_ids:
            vector = vectors[record_id]
            metadata = dict(getattr(vector, "metadata", None) or {})
            content = metadata.pop(self.TEXT_FIELD, "")
            documents.append(content if "documents" in include else None)
            metadatas.append(metadata if "metadatas" in include else None)
            values = getattr(vector, "values", None)
            embeddings.append(list(values) if values is not None and "embeddings" in include else None)
        return {"ids": ordered_ids, "documents": documents, "metadatas": metadatas, "embeddings": embeddings}

    def upsert(self, ids, documents, metadatas, embeddings):
        if not (len(ids) == len(documents) == len(metadatas) == len(embeddings)):
            raise ValueError("Pinecone upsert fields have inconsistent lengths.")
        self._invalidate_ids()
        for start in range(0, len(ids), 32):
            end = start + 32
            vectors = []
            for record_id, content, metadata, values in zip(ids[start:end], documents[start:end], metadatas[start:end], embeddings[start:end]):
                if len(values) != self.dimension:
                    raise ValueError(f"Embedding dimension {len(values)} does not match Pinecone index dimension {self.dimension}.")
                vectors.append({
                    "id": record_id,
                    "values": [float(value) for value in values],
                    "metadata": self._metadata(metadata, str(content)),
                })
            response = self.index.upsert(vectors=vectors, namespace=self.namespace)
            written = getattr(response, "upserted_count", len(vectors))
            if written != len(vectors):
                raise RuntimeError(f"Pinecone acknowledged {written} of {len(vectors)} vectors.")

    def add_documents(self, documents: List[Document], ids: Optional[List[str]] = None, embeddings=None):
        if not documents:
            return
        ids = ids or [doc.id for doc in documents]
        if any(not record_id for record_id in ids):
            raise ValueError("Every Pinecone document must have an ID.")
        if embeddings is None:
            raise ValueError("Embeddings must be supplied to PineconeVectorStore.add_documents().")
        self.upsert(ids, [doc.page_content for doc in documents], [doc.metadata for doc in documents], embeddings)

    def update(self, ids, metadatas):
        if len(ids) != len(metadatas):
            raise ValueError("Pinecone update fields have inconsistent lengths.")
        for record_id, metadata in zip(ids, metadatas):
            self.index.update(
                id=record_id,
                set_metadata=self._metadata(metadata),
                namespace=self.namespace,
            )

    def delete(self, ids):
        ids = list(ids)
        if ids:
            self._invalidate_ids()
        for start in range(0, len(ids), 1000):
            self.index.delete(ids=ids[start:start + 1000], namespace=self.namespace)

    def clear(self):
        self._invalidate_ids()
        self.index.delete(delete_all=True, namespace=self.namespace)

    def list_ids(self) -> list[str]:
        return self._all_ids()

    def count(self) -> int:
        return len(self._all_ids())

    def similarity_search_by_vector_with_relevance_scores(self, embedding, k=4, filter=None):
        if len(embedding) != self.dimension:
            raise ValueError(f"Query embedding dimension {len(embedding)} does not match Pinecone index dimension {self.dimension}.")
        options = {
            "vector": [float(value) for value in embedding],
            "top_k": min(int(k), 10_000),
            "namespace": self.namespace,
            "include_metadata": True,
            "include_values": False,
        }
        if filter:
            options["filter"] = filter
        response = self.index.query(**options)
        results = []
        for match in response.matches:
            metadata = dict(getattr(match, "metadata", None) or {})
            content = metadata.pop(self.TEXT_FIELD, "")
            document = Document(id=match.id, page_content=content, metadata=metadata)
            results.append((document, float(match.score)))
        return results
