"""Adaptive retrieval, reranking, diversity selection and extractive context assembly."""
import asyncio
import math
import time
from app.core.performance import rerank_cache, digest, latency, connection_limits
from app.core.evaluation import provider_call
from app.core.security import redact
from collections import defaultdict
from dataclasses import replace
import httpx

from app.config import settings
from app.core.hybrid_retrieval import complex_query, retrieval_limits, mmr, compress
from app.core.vector_store import VectorStoreManager
from app.core.provider_keys import embedding_api_keys, bearer_headers, retryable_provider_failure
from app.utils.logger import get_logger

logger = get_logger(__name__)


class RetrieverReranker:
    def __init__(self, vector_store: VectorStoreManager):
        self.vector_store = vector_store
        self.reranker_url = "https://api.jina.ai/v1/rerank"
        headers = {"Content-Type": "application/json"}
        limits = connection_limits()
        self.client = httpx.Client(headers=headers, timeout=settings.RERANK_TIMEOUT_SECONDS, limits=limits)
        self.async_client = httpx.AsyncClient(headers=headers, timeout=settings.RERANK_TIMEOUT_SECONDS, limits=limits)

    def _post_with_key_fallback(self,payload):
        keys=embedding_api_keys() or [""]
        deadline=time.monotonic()+settings.RERANK_TIMEOUT_SECONDS
        for index,api_key in enumerate(keys):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError("Reranker time budget exhausted")
            try:
                response=self.client.post(self.reranker_url,json=payload,headers=bearer_headers(api_key),timeout=remaining)
                response.raise_for_status()
                return response
            except Exception as exc:
                if index+1>=len(keys) or not retryable_provider_failure(exc):raise

    async def _apost_with_key_fallback(self,payload,timeout):
        keys=embedding_api_keys() or [""]
        deadline=time.monotonic()+timeout
        for index,api_key in enumerate(keys):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError("Reranker time budget exhausted")
            try:
                response=await asyncio.wait_for(self.async_client.post(
                    self.reranker_url,json=payload,headers=bearer_headers(api_key),timeout=remaining),timeout=remaining)
                response.raise_for_status()
                return response
            except Exception as exc:
                if index+1>=len(keys) or not retryable_provider_failure(exc):raise
        raise TimeoutError("Reranker time budget exhausted")

    def _limits(self, query, top_k, top_n):
        return retrieval_limits(query, top_k, top_n, settings.RETRIEVAL_TOP_K, settings.RERANK_TOP_N)

    @staticmethod
    def _needs_rerank(query, candidates, n):
        if len(candidates) < 2:
            return False
        # Short identifier and comparison queries can be hard; never skip solely by word count.
        return (complex_query(query) or len(candidates) <= n or
                candidates[0].score - candidates[min(n, len(candidates)-1)].score < .25)

    @staticmethod
    def _payload(query, candidates):
        return {"model": settings.RERANKER_MODEL, "query": redact(query),
                "top_n": len(candidates),
                "documents": [redact(c.record.doc.page_content) for c in candidates],
                "return_documents": False}

    @staticmethod
    def _rank_key(query,candidates):
        return digest([settings.RERANKER_MODEL,settings.SECURITY_PII_MASKING,redact(query),[redact(c.record.doc.page_content) for c in candidates]])
    @staticmethod
    def _cached_ranks(key,candidates):
        scores=rerank_cache.get(key) if settings.PERF_CACHE_ENABLED else None
        if scores is None:return None
        return sorted([replace(c,score=score) for c,score in zip(candidates,scores)],key=lambda c:-c.score)
    @staticmethod
    def _apply_ranks(response, candidates):
        response.raise_for_status()
        rankings = response.json()["results"]
        scores = {}
        for row in rankings:
            idx, score = row["index"], float(row["relevance_score"])
            if not isinstance(idx, int) or not 0 <= idx < len(candidates) or idx in scores or not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError("Invalid reranker ranking")
            scores[idx] = score
        if len(scores) != len(candidates):
            raise ValueError("Incomplete reranker ranking")
        for i, c in enumerate(candidates):
            c.score = scores[i]
        return sorted(candidates, key=lambda c: -c.score)

    @staticmethod
    def _finish(query, candidates, n, reranked):
        selected = mmr(candidates, n, settings.RETRIEVAL_MMR_DIVERSITY)
        results = []
        for c in selected:
            doc = c.record.doc
            text = c.context or doc.page_content
            excerpt = compress(query, text, settings.RETRIEVAL_CONTEXT_CHARS, doc.page_content)
            results.append({"content": excerpt, "metadata": {
                **{key:value for key,value in doc.metadata.items() if key!="table_row_json"}, "chunk_id": c.record.id,
                "context_chunk_ids": list(c.context_ids),
                "retrieval_channels": list(c.channels),
                "query_branches": list(c.query_branches),
                "score_type": "reranker_relevance" if reranked else "normalized_rrf",
                "context_compressed": excerpt != text,
            }, "score": float(c.score)})
        return results

    def retrieve_and_rerank(self, query, top_k=None, top_n=None, filters=()):
        k, n = self._limits(query, top_k, top_n)
        candidates = self.vector_store.hybrid_search(query, k, filters)
        reranked = False
        if self._needs_rerank(query, candidates, n):
            try:
                key=self._rank_key(query,candidates)
                result=self._cached_ranks(key,candidates)
                if result is None:
                    start=time.monotonic()
                    with provider_call("rerank",settings.RERANKER_MODEL) as usage:
                        response=self._post_with_key_fallback(self._payload(query,candidates))
                        if response.is_success:usage(response.json())
                    original=candidates
                    result=self._apply_ranks(response,candidates)
                    latency.observe("rerank",time.monotonic()-start)
                    if settings.PERF_CACHE_ENABLED:rerank_cache.put(key,[c.score for c in original])
                candidates=result;reranked=True
            except Exception as exc:
                latency.failure("rerank",settings.RERANK_TIMEOUT_SECONDS)
                logger.warning("Reranking unavailable (%s); using hybrid fusion", type(exc).__name__)
        return self._finish(query, candidates, n, reranked)

    @staticmethod
    def _fuse_queries(branches, k):
        """Second-stage RRF across independent query branches, preserving coverage."""
        scores, records, labels, channels = defaultdict(float), {}, defaultdict(list), defaultdict(list)
        total = 0.0
        for label, results, weight in branches:
            if not results:
                continue
            total += weight / 61
            for rank, candidate in enumerate(results, 1):
                rid = candidate.record.id
                scores[rid] += weight / (60 + rank)
                records.setdefault(rid, candidate)
                labels[rid].extend([label,*candidate.query_branches])
                channels[rid].extend(candidate.channels)
        if not scores:
            return []
        ranked = sorted(scores, key=lambda rid: (-scores[rid], rid))
        # Keep the highest-ranked hit from each decomposition branch in the
        # candidate pool when it fits; final ranking still uses actual evidence.
        reserved = []
        for label, results, _ in branches:
            if label.startswith("subquestion:") and results:
                rid = results[0].record.id
                if rid not in reserved:
                    reserved.append(rid)
        # Always retain at least the overall best hit, even at a small explicit K.
        chosen = list(dict.fromkeys([ranked[0], *reserved, *ranked]))[:k]
        chosen.sort(key=lambda rid: (-scores[rid], rid))
        return [replace(records[rid],score=scores[rid]/total,
                        channels=tuple(dict.fromkeys(channels[rid])),
                        query_branches=tuple(dict.fromkeys(labels[rid]))) for rid in chosen]

    async def _planned_candidates(self, plan, k, filters):
        queries = plan.search_queries()
        primary = queries[0]
        # The main branch must succeed. Optional variants (including HyDE) have
        # bounded lifetimes; their failures cannot silently replace the main branch.
        branches = []
        subquestions = {q.casefold().rstrip("?.!"): i for i,q in enumerate(plan.subquestions,1)}
        async def branch(label, awaitable, weight):
            try:
                results = await asyncio.wait_for(awaitable, timeout=settings.QUERY_BRANCH_TIMEOUT_SECONDS)
                return label, results, weight
            except Exception as exc:
                if label=="primary":raise
                logger.warning("Optional query branch %s failed (%s)",label,type(exc).__name__)
                return label, [], weight
        tasks = [branch("primary",self.vector_store.ahybrid_search(primary,k,filters),1.5)]
        for i,q in enumerate(queries[1:],1):
            key = q.casefold().rstrip("?.!")
            label = f"subquestion:{subquestions[key]}" if key in subquestions else "step_back" if q==plan.step_back_query else f"variant:{i}"
            weight = .85 if label.startswith("subquestion:") else .7
            tasks.append(branch(label,self.vector_store.ahybrid_search(q,k,filters),weight))
        if plan.hypothetical_document:
            tasks.append(branch("hyde",self.vector_store.ahyde_search(primary,plan.hypothetical_document,k,filters),.6))
        running=[asyncio.create_task(task) for task in tasks]
        try:branches=await asyncio.gather(*running)
        except BaseException:
            for task in running:task.cancel()
            await asyncio.gather(*running,return_exceptions=True)
            raise
        if len(branches)==1:
            return [replace(c,query_branches=("primary",)) for c in branches[0][1]]
        return self._fuse_queries(branches,k)

    def _planned_limits(self, query, top_k, top_n, plan):
        search_query = plan.standalone_query if plan else query
        k, n = self._limits(search_query, top_k, top_n)
        if plan and plan.complexity=="complex":
            if top_k is None:
                k = min(50,max(k,settings.RETRIEVAL_TOP_K*2,top_n or 0))
            if top_n is None:
                n = min(k,20,max(n,settings.RERANK_TOP_N+2))
        return k,n

    async def retrieve_architected(self, query, top_k=None, top_n=None, filters=(), plan=None, architecture="auto"):
        from app.core.architectures import ArchitectureEngine
        k,n=self._planned_limits(query,top_k,top_n,plan)
        return await ArchitectureEngine(self).execute(query,plan,k,n,filters,architecture)

    async def async_retrieve_and_rerank(self, query, top_k=None, top_n=None, filters=(), plan=None, allow_rerank=True):
        search_query=plan.standalone_query if plan else query
        k,n=self._planned_limits(query,top_k,top_n,plan)
        candidates=await self._planned_candidates(plan,k,filters) if plan else await self.vector_store.ahybrid_search(query,k,filters)
        return await self._rerank_candidates(search_query,candidates,n,allow_rerank)

    async def async_retrieve_fast(self,query,top_k=None,top_n=None,filters=(),plan=None):
        search_query=plan.standalone_query if plan else query
        k,n=self._limits(search_query,top_k,top_n)
        candidates=await self.vector_store.ahybrid_search(search_query,k,filters)
        return self._finish(search_query,candidates,n,False)

    async def _rerank_candidates(self,search_query,candidates,n,allow_rerank=True):
        reranked = False
        if allow_rerank and self._needs_rerank(search_query, candidates, n):
            try:
                key=self._rank_key(search_query,candidates)
                result=self._cached_ranks(key,candidates)
                if result is None:
                    start=time.monotonic()
                    timeout=latency.budget("rerank",settings.RERANK_TIMEOUT_SECONDS)
                    with provider_call("rerank",settings.RERANKER_MODEL) as usage:
                        response=await self._apost_with_key_fallback(self._payload(search_query,candidates),timeout)
                        if response.is_success:usage(response.json())
                    original=candidates
                    result=self._apply_ranks(response,candidates)
                    if settings.PERF_CACHE_ENABLED:rerank_cache.put(key,[c.score for c in original])
                    latency.observe("rerank",time.monotonic()-start)
                candidates=result;reranked=True
            except Exception as exc:
                latency.failure("rerank",settings.RERANK_TIMEOUT_SECONDS)
                logger.warning("Reranking unavailable (%s); using hybrid fusion", type(exc).__name__)
        return self._finish(search_query, candidates, n, reranked)
