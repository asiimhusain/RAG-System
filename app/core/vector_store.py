import httpx
import asyncio
import hashlib
import json
import struct
import threading
import time
from datetime import datetime, timezone
import math
from functools import lru_cache
from collections import OrderedDict
from typing import List, Dict, Tuple, Optional
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_chroma import Chroma
from app.config import settings
from app.core.hybrid_retrieval import HybridIndex
from app.core.document_processor import SCHEMA, document_identity, profile_document, embedding_input
from app.core.document_catalog import complete_groups, groups_from_metadata, version_list, scope_metadata, scoped_identity, catalog_key
from app.utils.logger import get_logger
from app.core.performance import retrieval_cache, invalidate_knowledge, digest, connection_limits
from app.core.evaluation import provider_call
from app.core.security import redact, provider_observed
from app.core.provider_keys import embedding_api_keys, bearer_headers, retryable_provider_failure
import uuid

logger = get_logger(__name__)

# Global in-memory LRU cache for query embeddings to ensure 0ms latency for repeated queries
_EMBEDDING_CACHE: OrderedDict[tuple, List[float]] = OrderedDict()
_MAX_CACHE_SIZE = 256
_CACHE_LOCK = threading.Lock()
_EMBEDDING_CACHE_HITS = 0
_EMBEDDING_CACHE_MISSES = 0

def _get_cached_embedding(key):
    global _EMBEDDING_CACHE_HITS,_EMBEDDING_CACHE_MISSES
    with _CACHE_LOCK:
        value = _EMBEDDING_CACHE.get(key)
        if value is not None:
            _EMBEDDING_CACHE.move_to_end(key)
            _EMBEDDING_CACHE_HITS+=1
        else:
            _EMBEDDING_CACHE_MISSES+=1
        return value

def _embedding_cache_key(model,text):
    return (model,settings.SECURITY_PII_MASKING,hashlib.sha256(text.encode("utf-8")).digest())


def _put_cached_embedding(key, value):
    with _CACHE_LOCK:
        _EMBEDDING_CACHE[key] = value
        _EMBEDDING_CACHE.move_to_end(key)
        if len(_EMBEDDING_CACHE) > _MAX_CACHE_SIZE:
            _EMBEDDING_CACHE.popitem(last=False)

def embedding_cache_stats():
    with _CACHE_LOCK:
        return {"entries":len(_EMBEDDING_CACHE),"hits":_EMBEDDING_CACHE_HITS,"misses":_EMBEDDING_CACHE_MISSES}


class JinaEmbeddings(Embeddings):
    def __init__(self, api_key: str, model: str):
        self.api_key = (api_key or "").strip()
        self.model = model
        self.url = "https://api.jina.ai/v1/embeddings"
        self.headers = {"Content-Type": "application/json"}
        # Keep-alive clients with connection pooling
        limits = connection_limits()
        self.client = httpx.Client(headers=self.headers, timeout=8.0, limits=limits)
        self.async_client = httpx.AsyncClient(headers=self.headers, timeout=8.0, limits=limits)

    def _api_keys(self):
        keys=embedding_api_keys()
        if self.api_key and self.api_key not in keys:keys.insert(0,self.api_key)
        return keys

    def _post_with_key_fallback(self,data):
        keys=self._api_keys()
        if not keys:raise ValueError("JINA_API_KEY is missing. Please configure JINA_API_KEY in your .env file.")
        deadline=time.monotonic()+8.0
        response=None
        for index,key in enumerate(keys):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError("Embedding provider time budget exhausted")
            try:
                response=self.client.post(self.url,json=data,headers=bearer_headers(key),timeout=remaining)
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                if index+1<len(keys) and retryable_provider_failure(exc):continue
                detail=response.text
                logger.error("Embedding provider returned HTTP %s",response.status_code)
                if response.status_code==403 or "INSUFFICIENT_BALANCE" in detail:
                    raise RuntimeError("Jina API Error: Insufficient account balance. Please check the configured JINA_API_KEY account balance.") from exc
                raise RuntimeError(f"Jina API Error ({response.status_code})") from exc
            except Exception as exc:
                if index+1>=len(keys) or not retryable_provider_failure(exc):raise
        raise TimeoutError("Embedding provider time budget exhausted")

    async def _apost_with_key_fallback(self,data):
        keys=self._api_keys()
        if not keys:raise ValueError("JINA_API_KEY is missing. Please configure JINA_API_KEY in your .env file.")
        deadline=time.monotonic()+8.0
        response=None
        for index,key in enumerate(keys):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError("Embedding provider time budget exhausted")
            try:
                response=await asyncio.wait_for(self.async_client.post(
                    self.url,json=data,headers=bearer_headers(key),timeout=remaining),timeout=remaining)
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                if index+1<len(keys) and retryable_provider_failure(exc):continue
                detail=response.text
                logger.error("Embedding provider returned HTTP %s",response.status_code)
                if response.status_code==403 or "INSUFFICIENT_BALANCE" in detail:
                    raise RuntimeError("Jina API Error: Insufficient account balance.") from exc
                raise RuntimeError(f"Jina API Error ({response.status_code})") from exc
            except Exception as exc:
                if index+1>=len(keys) or not retryable_provider_failure(exc):raise
        raise TimeoutError("Embedding provider time budget exhausted")

    def embed_documents(self, texts: List[str], task: str = "retrieval.passage") -> List[List[float]]:
        if not texts:
            return []
        if not self._api_keys():
            logger.error("Jina API key is missing. Please set JINA_API_KEY in your .env file.")
            raise ValueError("JINA_API_KEY is missing. Please configure JINA_API_KEY in your .env file.")
        
        batch_size = settings.PERF_EMBED_BATCH_SIZE
        embeddings = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            data = {
                "model": self.model,
                "task": task,
                "normalized": True,
                "input": [redact(x) for x in batch]
            }
            with provider_call("embedding",self.model) as usage:
                res = self._post_with_key_fallback(data)
                usage(res.json())
            result = res.json()
            embeddings.extend(self._vectors(result, len(batch)))

        return embeddings

    async def aembed_documents(self, texts: List[str], task: str = "retrieval.passage") -> List[List[float]]:
        if not texts:
            return []
        if not self._api_keys():
            logger.error("Jina API key is missing. Please set JINA_API_KEY in your .env file.")
            raise ValueError("JINA_API_KEY is missing. Please configure JINA_API_KEY in your .env file.")
        
        batch_size = settings.PERF_EMBED_BATCH_SIZE
        batches = [texts[i:i + batch_size] for i in range(0, len(texts), batch_size)]

        async def fetch_batch(batch):
            data = {
                "model": self.model,
                "task": task,
                "normalized": True,
                "input": [redact(x) for x in batch]
            }
            with provider_call("embedding",self.model) as usage:
                res = await self._apost_with_key_fallback(data)
                usage(res.json())
            result = res.json()
            return self._vectors(result, len(batch))

        batch_results = []
        for offset in range(0,len(batches),settings.PERF_EMBED_CONCURRENCY):
            batch_results.extend(await asyncio.gather(*(fetch_batch(b) for b in batches[offset:offset+settings.PERF_EMBED_CONCURRENCY])))
        embeddings = []
        for r in batch_results:
            embeddings.extend(r)
        return embeddings

    @staticmethod
    def _vectors(result, count):
        rows=result["data"]
        if len(rows)!=count:raise ValueError("Incomplete embedding batch")
        if any("index" in row for row in rows):
            if not all("index" in row for row in rows):raise ValueError("Mixed embedding indexes")
            rows=sorted(rows,key=lambda row:row["index"])
            if [r["index"] for r in rows]!=list(range(count)):raise ValueError("Invalid embedding indexes")
        vectors=[row["embedding"] for row in rows]
        if not vectors or not vectors[0] or any(len(v)!=len(vectors[0]) or not all(math.isfinite(x) for x in v) for v in vectors):
            raise ValueError("Invalid embedding vectors")
        return vectors

    def embed_query(self, text: str) -> List[float]:
        cleaned = text.strip()
        key=_embedding_cache_key(self.model,cleaned)
        cached = _get_cached_embedding(key)
        if cached is not None:
            return cached
        
        result = self.embed_documents([cleaned], task="retrieval.query")[0]
        _put_cached_embedding(key, result)
        return result

    async def aembed_query(self, text: str) -> List[float]:
        cleaned = text.strip()
        key=_embedding_cache_key(self.model,cleaned)
        cached = _get_cached_embedding(key)
        if cached is not None:
            return cached
        
        res = await self.aembed_documents([cleaned], task="retrieval.query")
        result = res[0]
        _put_cached_embedding(key, result)
        return result

class LocalEmbeddings(Embeddings):
    """Optional pre-downloaded SentenceTransformer model; no network downloads."""
    def __init__(self,path):
        from pathlib import Path
        resolved=Path(path).expanduser().resolve(strict=True)
        if not resolved.is_dir():raise ValueError("Local embedding path must be a model directory")
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:raise RuntimeError("Install requirements-local-embeddings.txt first") from exc
        # A changed model directory gets a distinct namespace. Keep model
        # artifacts immutable rather than replacing files in place.
        manifest=[(str(f.relative_to(resolved)),f.stat().st_size,f.stat().st_mtime_ns)
                  for f in sorted(resolved.rglob("*")) if f.is_file()]
        self.model="local-"+digest([str(resolved),manifest])[:16]
        self.encoder=SentenceTransformer(str(resolved),local_files_only=True,trust_remote_code=False)
        self.lock=threading.Lock()
    def embed_documents(self,texts,task="retrieval.passage"):
        if not texts:return []
        with self.lock:
            return self.encoder.encode(texts,batch_size=settings.PERF_EMBED_BATCH_SIZE,normalize_embeddings=True,show_progress_bar=False).tolist()
    def embed_query(self,text):
        cleaned=text.strip()
        key=_embedding_cache_key(self.model,cleaned)
        cached=_get_cached_embedding(key)
        if cached is not None:return cached
        result=self.embed_documents([cleaned],task="retrieval.query")[0]
        _put_cached_embedding(key,result)
        return result
    async def aembed_documents(self,texts,task="retrieval.passage"):return await asyncio.to_thread(self.embed_documents,texts,task)
    async def aembed_query(self,text):return await asyncio.to_thread(self.embed_query,text)

class VectorStoreManager:
    def __init__(self):
        logger.info(f"Initializing embedding model: {settings.EMBEDDING_MODEL}")
        self.embeddings = LocalEmbeddings(settings.PERF_LOCAL_EMBEDDING_PATH) if settings.PERF_LOCAL_EMBEDDING_PATH else JinaEmbeddings(
            api_key=settings.JINA_API_KEY, model=settings.EMBEDDING_MODEL)
        self.collection_name = "rag_collection_"+self.embeddings.model if settings.PERF_LOCAL_EMBEDDING_PATH else "rag_collection"
        self.active_mode = settings.CHROMA_MODE
        self.vector_store = self._init_vector_store(self.active_mode)
        self._store_lock = threading.RLock()
        self._replica = None
        self._read_only_failover = False
        self._verified_digest = None
        if settings.CHROMA_SAFE_FAILOVER:
            self._configure_replica()

    def _init_cloud_store(self):
        import chromadb
        if not settings.CHROMA_API_KEY or not settings.CHROMA_TENANT:
            raise ValueError("Chroma Cloud API key or Tenant ID missing.")
        logger.info("Attempting to connect to Chroma Cloud...")
        chroma_client = chromadb.CloudClient(
            api_key=settings.CHROMA_API_KEY,
            tenant=settings.CHROMA_TENANT,
            database=settings.CHROMA_DATABASE
        )
        store = Chroma(
            client=chroma_client,
            collection_name=getattr(self,"collection_name","rag_collection"),
            embedding_function=self.embeddings
        )
        store._client.heartbeat()
        logger.info("Successfully connected to online Chroma Cloud.")
        return store

    def _init_local_store(self):
        logger.info("Using OFFLINE local ChromaDB for instant vector search.")
        return Chroma(
            collection_name=getattr(self,"collection_name","rag_collection"),
            embedding_function=self.embeddings,
            persist_directory=str(settings.DB_DIR)
        )

    def _init_vector_store(self, preferred_mode: str):
        # Local and cloud stores are independent. Never silently switch to an
        # unverified replica: it could answer with incomplete or stale data.
        if preferred_mode == "local":
            return self._init_local_store()
        if preferred_mode == "cloud":
            return self._init_cloud_store()
        raise ValueError("Invalid Chroma storage mode")

    @staticmethod
    def _fingerprint(store):
        """Hash every record, including vectors, before allowing replica use."""
        count = store._collection.count()
        hashes = []
        for offset in range(0, count, 256):
            rows = store.get(limit=256, offset=offset, include=["documents", "metadatas", "embeddings"])
            ids, embeddings = rows["ids"], rows["embeddings"]
            for i, record_id in enumerate(ids):
                metadata = [record_id, rows["documents"][i], rows["metadatas"][i]]
                h = hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode())
                vector = embeddings[i]
                h.update(struct.pack(f"<{len(vector)}f", *vector))
                hashes.append(h.digest())
        if len(hashes) != count or store._collection.count() != count:
            raise RuntimeError("Collection changed during verification")
        return hashlib.sha256(b"".join(sorted(hashes))).hexdigest()

    def _configure_replica(self):
        """Opt-in only; never upload existing records or choose an unequal replica."""
        opposite = "cloud" if self.active_mode == "local" else "local"
        try:
            replica = self._init_vector_store(opposite)
            original = self._fingerprint(self.vector_store)
            if self._fingerprint(replica) != original:
                logger.warning("Replica differs; safe failover disabled until collections are migrated")
                return
            self._replica = replica
            self._verified_digest = original
        except Exception:
            logger.warning("Replica verification failed; using only the configured store")

    def _metadata_rows(self, where=None):
        store=self.vector_store
        options={"where":where} if where else {}
        rows=[];offset=0
        while True:
            batch=store.get(limit=256,offset=offset,include=["metadatas"],**options)
            ids=batch["ids"]
            rows.extend(zip(ids,batch["metadatas"]))
            if len(ids)<256:break
            offset+=len(ids)
        return rows

    def list_document_versions(self):
        with self._store_lock:
            return version_list(self._metadata_rows())

    def _duplicate(self, identity, base='default', folder='', sync_id=''):
        rows=self._metadata_rows({"content_hash":{"$eq":identity["content_hash"]}})
        groups={doc_id:group for doc_id,group in complete_groups(rows).items()
                if scope_metadata(group[0][1])==(base,folder) and (group[0][1].get("sync_source_id") or "")==sync_id}
        if not groups:
            return None
        same_family={doc_id:group for doc_id,group in groups.items()
                     if group[0][1].get("document_family")==identity["document_family"]}
        if same_family:
            if sync_id:
                latest=max(complete_groups(self._metadata_rows({"document_family":{"$eq":identity["document_family"]}})).values(),key=lambda g:g[0][1]["document_version"])
                if latest[0][1]["content_hash"]!=identity["content_hash"]:return None
                groups={latest[0][1]["document_id"]:latest}
            else:groups=same_family
        elif sync_id or complete_groups(self._metadata_rows({"document_family":{"$eq":identity["document_family"]}})):
            # A changed existing document must get its own version even if a
            # different filename already has identical extracted content.
            return None
        # Prefer an exact-name match when available, then a deterministic canonical document.
        doc_id,group=min(groups.items(),key=lambda pair:(pair[1][0][1].get("document_family")!=identity["document_family"],
                                                         pair[0]!=identity["document_id"],pair[0]))
        meta=group[0][1]
        return {"document_id":doc_id,"source_file":meta["source_file"],"version":meta["document_version"],
                "chunk_count":len(group),"duplicate":True,"reused_embeddings":len(group),"new_embeddings":0,
                "quality_status":meta.get("quality_status"),"semantic_method":meta.get("semantic_method")}

    def ingest_document(self, processor, extracted, filename, category=None, document_date=None, profile=None, knowledge_base_id='default', folder='', sync_source_id=''):
        # Serialise duplicate checking, semantic planning, version allocation and writes.
        with self._store_lock:
            identity=scoped_identity(document_identity(extracted,filename),knowledge_base_id,folder,sync_source_id)
            duplicate=self._duplicate(identity,knowledge_base_id,folder,sync_source_id)
            if duplicate:
                return duplicate
            if getattr(self,"_read_only_failover",False):
                raise RuntimeError("Replica is in read-only failover mode; restore the primary before indexing")
            if sync_source_id:
                versions=complete_groups(self._metadata_rows({"document_family":{"$eq":identity["document_family"]}}))
                if identity["document_id"] in versions:
                    previous=max(versions.values(),key=lambda g:g[0][1]["document_version"])[0][1]["document_id"]
                    identity["document_id"]=hashlib.sha256((identity["document_id"]+"\0"+previous).encode()).hexdigest()
            profile={**(profile or profile_document(extracted,filename,category)),**identity}
            embedder=self.embeddings.embed_documents if settings.DOCUMENT_SEMANTIC_EMBEDDINGS else None
            chunks=processor.chunk_text(extracted,filename,category,document_date,semantic_embedder=embedder,profile=profile)
            if not chunks:
                raise ValueError("No readable chunks")
            for chunk in chunks:chunk.metadata.update(knowledge_base_id=knowledge_base_id,folder=folder,sync_source_id=sync_source_id)
            return self._index_managed_chunks(chunks,checked_duplicate=True)

    def _index_managed_chunks(self, documents, checked_duplicate=False):
        with self._store_lock:
            first=documents[0].metadata
            identity={key:first[key] for key in ("document_id","content_hash","document_family")}
            if any(any(doc.metadata.get(key)!=value for key,value in identity.items()) for doc in documents):
                raise ValueError("Managed chunks must belong to one document version")
            if not checked_duplicate:
                duplicate=self._duplicate(identity,*scope_metadata(first),first.get("sync_source_id") or "")
                if duplicate:return duplicate
            if getattr(self,"_read_only_failover",False):
                raise RuntimeError("Replica is in read-only failover mode; restore the primary before indexing")
            family=identity["document_family"]
            store=self.vector_store
            rows=self._metadata_rows({"document_family":{"$eq":family}})
            groups=groups_from_metadata(rows)
            complete=complete_groups(rows)
            # Reuse an incomplete version number only when retrying that exact document.
            retry=groups.get(identity["document_id"])
            version=retry[0][1]["document_version"] if retry else max(
                (meta["document_version"] for _,meta in rows if isinstance(meta.get("document_version"),int)),default=0)+1
            prior=max((group for group in complete.values() if group[0][1]["document_version"]<version),
                      key=lambda group:group[0][1]["document_version"],default=None)
            previous=prior[0][1] if prior else {}
            indexed_at=datetime.now(timezone.utc).isoformat()
            inputs=[embedding_input(doc) for doc in documents]
            model=getattr(self.embeddings,"model",settings.EMBEDDING_MODEL)
            if not isinstance(model,str):model=settings.EMBEDDING_MODEL
            keys=[hashlib.sha256((model+"\0"+redact(text)).encode()).hexdigest() for text in inputs]
            attempt=hashlib.sha256(("layout-v3\0"+"\0".join(keys)).encode()).hexdigest()
            ids=[hashlib.sha256((SCHEMA+"\0"+identity["document_id"]+"\0"+attempt+"\0"+str(i)).encode()).hexdigest()
                 for i,doc in enumerate(documents)]
            # Reuse identical embedding inputs in this document family only.
            # Metadata changes alone never trigger an unnecessary embedding request.
            needed=set(keys); cache={}
            matching=[rid for rid,meta in rows if meta.get("embedding_input_hash") in needed and meta.get("embedding_model")==model]
            for i in range(0,len(matching),256):
                page=store.get(ids=matching[i:i+256],include=["metadatas","embeddings"])
                for meta,vector in zip(page["metadatas"],page["embeddings"]):
                    if vector is not None and len(vector) and all(math.isfinite(float(v)) for v in vector):
                        cache[meta["embedding_input_hash"]]=list(map(float,vector))
            missing={}
            for key,text in zip(keys,inputs):
                if key not in cache:missing.setdefault(key,text)
            fresh=self.embeddings.embed_documents(list(missing.values())) if missing else []
            if len(fresh)!=len(missing):
                raise RuntimeError("Embedding provider returned an incomplete batch")
            for key,vector in zip(missing,fresh):
                if not len(vector) or not all(math.isfinite(float(v)) for v in vector):
                    raise RuntimeError("Invalid document embedding")
                cache[key]=list(map(float,vector))
            vectors=[cache[key] for key in keys]
            if len({len(vector) for vector in vectors})!=1:
                raise RuntimeError("Inconsistent embedding dimensions")
            metas=[]
            for i,(doc,key) in enumerate(zip(documents,keys)):
                meta={**doc.metadata,"document_version":version,"chunk_index":i,"chunk_total":len(documents),
                      "embedding_input_hash":key,"embedding_model":model,"indexed_at":indexed_at,"ingestion_attempt":attempt,
                      "previous_document_id":previous.get("document_id","")}
                metas.append(meta)
            # A batch failure may leave records, but completeness checks hide
            # them until all chunk indexes of the version exist.
            replica=self._replica if self._verified_digest is not None else None
            self._verified_digest=None
            self._hybrid_snapshot=None;invalidate_knowledge()
            def write(target):
                for start in range(0,len(ids),256):
                    end=start+256
                    target._collection.upsert(ids=ids[start:end],documents=[d.page_content for d in documents[start:end]],
                                              metadatas=metas[start:end],embeddings=vectors[start:end])
            write(store)
            verified=complete_groups(self._metadata_rows({"document_id":{"$eq":identity["document_id"]}}))
            if identity["document_id"] not in verified:
                raise RuntimeError("Document version is not completely indexed")
            if replica is not None:
                try:
                    write(replica)
                    digest=self._fingerprint(store)
                    if self._fingerprint(replica)==digest:self._verified_digest=digest
                    else:logger.warning("Replica divergence detected; safe failover disabled")
                except Exception:
                    logger.warning("Primary version indexed; mirror unavailable, failover disabled")
            return {"document_id":identity["document_id"],"source_file":first["source_file"],"version":version,
                    "chunk_count":len(documents),"duplicate":False,"reused_embeddings":len(documents)-len(missing),
                    "new_embeddings":len(missing),"quality_status":first.get("quality_status"),
                    "semantic_method":first.get("semantic_method")}

    def add_documents(self, documents: List[Document]):
        if not documents:
            return
        if all(doc.metadata.get("chunking_schema")==SCHEMA for doc in documents):
            return self._index_managed_chunks(documents)
        ids = [hashlib.sha256((str(doc.metadata.get("source_file", "")) + "\0" + str(i) + "\0" + doc.page_content).encode()).hexdigest() for i, doc in enumerate(documents)]
        with self._store_lock:
            if getattr(self, "_read_only_failover", False):
                raise RuntimeError("Replica is in read-only failover mode; restore the primary before indexing")
            self._hybrid_snapshot = None;invalidate_knowledge()  # Rebuild after every attempted write, including partial failures.
            replica = self._replica if self._verified_digest is not None else None
            # Any partial write immediately invalidates the safe-failover certificate.
            self._verified_digest = None
            if replica is None:
                self.vector_store.add_documents(documents, ids=ids)
            else:
                # Generate each embedding once so both replicas receive identical vectors.
                texts = [doc.page_content for doc in documents]
                metadata = [doc.metadata for doc in documents]
                embeddings = self.embeddings.embed_documents(texts)
                self.vector_store._collection.upsert(ids=ids, documents=texts, metadatas=metadata, embeddings=embeddings)
                try:
                    replica._collection.upsert(ids=ids, documents=texts, metadatas=metadata, embeddings=embeddings)
                    digest = self._fingerprint(self.vector_store)
                    if self._fingerprint(replica) == digest:
                        self._verified_digest = digest
                    else:
                        logger.warning("Replica divergence detected; safe failover disabled")
                except Exception:
                    logger.warning("Primary write succeeded; mirror unavailable, failover disabled")
            logger.info("Indexed %s chunks in %s", len(documents), self.active_mode)

    def manage_document(self,key,category=None,delete=False):
        """Operate on the entire exact document family, including historical chunks."""
        with self._store_lock:
            if self._read_only_failover:raise RuntimeError("Replica is read-only.")
            rows=self._metadata_rows()
            selected=[(rid,m) for rid,m in rows if catalog_key(m)==key]
            if not selected:return None
            first=selected[0][1] or {};family=first.get("document_family")
            if first.get("chunking_schema")==SCHEMA and family:
                selected=[(rid,m) for rid,m in rows if scope_metadata(m)==scope_metadata(first) and
                          (m.get("document_family")==family or (m.get("chunking_schema")!=SCHEMA and m.get("source_file")==first.get("source_file") and not first.get("sync_source_id")))]
            if len(selected)>5000:raise ValueError("Document family exceeds management batch limit.")
            ids=[rid for rid,_ in selected];store=self.vector_store
            replica=self._replica if self._verified_digest is not None else None
            self._verified_digest=None;self._hybrid_snapshot=None;invalidate_knowledge()
            def apply(target):
                if delete:target._collection.delete(ids=ids)
                else:target._collection.update(ids=ids,metadatas=[{"category":category,"category_source":"manual"} for _ in ids])
            apply(store)
            if delete and store.get(ids=ids,include=["metadatas"])["ids"]:raise RuntimeError("Document family deletion was incomplete.")
            if replica is not None:
                try:
                    apply(replica)
                    digest=self._fingerprint(store)
                    if self._fingerprint(replica)==digest:self._verified_digest=digest
                except Exception:logger.warning("Knowledge change succeeded on primary; replica failover disabled")
            return {"affected_chunks":len(ids),"knowledge_base_id":scope_metadata(first)[0],"folder":scope_metadata(first)[1]}

    def clear_index(self):
        """Clear only the configured index, including historical and legacy chunks."""
        with self._store_lock:
            if self._read_only_failover:
                raise ValueError("The active replica is read-only. Restore the primary before clearing.")
            store=self.vector_store
            replica=self._replica
            if replica is not None and self._verified_digest is None:
                raise ValueError("The configured replica is not verified. Reconcile it before clearing.")
            if replica is not None and self._fingerprint(store)!=self._fingerprint(replica):
                raise ValueError("The configured replica differs from the primary. Reconcile it before clearing.")
            ids=[rid for rid,_ in self._metadata_rows()]
            if len(ids)!=store._collection.count():
                raise RuntimeError("Index changed while preparing reset.")
            self._verified_digest=None
            self._hybrid_snapshot=None
            invalidate_knowledge()
            try:
                for target in (store,replica):
                    if target is None:continue
                    for offset in range(0,len(ids),256):
                        target._collection.delete(ids=ids[offset:offset+256])
                    if target._collection.count()!=0:
                        raise RuntimeError("Knowledge index was not fully cleared.")
                if replica is not None:
                    fingerprint=self._fingerprint(store)
                    if self._fingerprint(replica)==fingerprint:self._verified_digest=fingerprint
                return len(ids)
            finally:
                self._hybrid_snapshot=None
                invalidate_knowledge()

    def count(self) -> int:
        started=time.monotonic()
        try:
            value=self.vector_store._collection.count()
            provider_observed("chroma",True,time.monotonic()-started)
            return value
        except Exception:
            provider_observed("chroma",False,time.monotonic()-started)
            raise

    def _search_vector(self, embedding, top_k, where=None):
        options = {"filter": where} if where else {}
        if self._replica is None:
            return self.vector_store.similarity_search_by_vector_with_relevance_scores(embedding, k=top_k, **options)
        with self._store_lock:
            try:
                return self.vector_store.similarity_search_by_vector_with_relevance_scores(embedding, k=top_k, **options)
            except Exception:
                if self._replica is None or self._verified_digest is None:
                    raise
                try:
                    if self._fingerprint(self._replica) != self._verified_digest:
                        raise RuntimeError("Replica is not synchronized")
                    results = self._replica.similarity_search_by_vector_with_relevance_scores(embedding, k=top_k, **options)
                except Exception:
                    self._verified_digest = None
                    raise
                self.vector_store, self._replica = self._replica, self.vector_store
                self.active_mode = "cloud" if self.active_mode == "local" else "local"
                # The failed former primary cannot be trusted until explicitly reverified.
                self._verified_digest = None
                self._read_only_failover = True
                logger.warning("Switched to verified read-only replica; restore the primary before indexing")
                return results

    def similarity_search_with_score(self, query: str, top_k: int) -> List[Tuple[Document, float]]:
        return self._search_vector(self.embeddings.embed_query(query), top_k)

    async def asimilarity_search_with_score(self, query: str, top_k: int) -> List[Tuple[Document, float]]:
        embedding = await self.embeddings.aembed_query(query)
        return await asyncio.to_thread(self._search_vector, embedding, top_k)


    def _hybrid_search_vector(self, query, embedding, top_k, filters):
        # Keep the snapshot and dense results on the same active collection.
        conditions = [{key: {"$" + op: value}} for key, op, value in filters if key not in {"knowledge_base_id","folder"} or value not in {"default",""}]
        where = {"$and": conditions} if len(conditions) > 1 else conditions[0] if conditions else None
        with self._store_lock:
            dense = self._search_vector(embedding, top_k, where)
            index = self._snapshot_locked()
        return index.search(query, embedding, dense, top_k, filters)

    def _snapshot_locked(self):
        store = self.vector_store
        count = store._collection.count()
        now = time.monotonic()
        snapshot = getattr(self, "_hybrid_snapshot", None)
        if snapshot is None or snapshot[0] is not store or snapshot[1] != count or now - snapshot[2] >= settings.HYBRID_INDEX_TTL_SECONDS:
            snapshot = (store, count, now, HybridIndex.from_store(store))
            self._hybrid_snapshot = snapshot
            self._snapshot_generation=uuid.uuid4().hex
        return snapshot[3]

    def architecture_snapshot(self):
        with self._store_lock:
            return self._snapshot_locked()

    def _retrieval_key(self,query,top_k,filters,hypothetical=None):
        if not settings.PERF_CACHE_ENABLED or self.active_mode!="local" or self._replica is not None:return None
        with self._store_lock:
            index=self._snapshot_locked()
            if not hasattr(self,"_cache_namespace"):self._cache_namespace=uuid.uuid4().hex
            return digest([self._cache_namespace,self._snapshot_generation,query,top_k,sorted(filters),hypothetical])
    def _cached_result(self,key,query,embedding,top_k,filters,hypothetical=None):
        result=self._hybrid_search_vector(query,embedding,top_k,filters)
        if key is not None and key==self._retrieval_key(query,top_k,filters,hypothetical):
            retrieval_cache.put(key,result)
        return result

    def hybrid_search(self, query, top_k, filters=()):
        key=self._retrieval_key(query,top_k,filters)
        cached=retrieval_cache.get(key) if key else None
        if cached is not None:return cached
        return self._cached_result(key,query,self.embeddings.embed_query(query),top_k,filters)

    async def ahybrid_search(self, query, top_k, filters=()):
        key=await asyncio.to_thread(self._retrieval_key,query,top_k,filters)
        cached=retrieval_cache.get(key) if key else None
        if cached is not None:return cached
        embedding = await self.embeddings.aembed_query(query)
        return await asyncio.to_thread(self._cached_result,key,query,embedding,top_k,filters)


    async def ahyde_search(self, query, hypothetical_document, top_k, filters=()):
        # Jina's default document task is retrieval.passage. Generated text is
        # used only as an embedding input, never as a document or evidence.
        key=await asyncio.to_thread(self._retrieval_key,query,top_k,filters,hypothetical_document)
        cached=retrieval_cache.get(key) if key else None
        if cached is not None:return cached
        embedding = (await self.embeddings.aembed_documents([hypothetical_document]))[0]
        return await asyncio.to_thread(self._cached_result,key,query,embedding,top_k,filters,hypothetical_document)
