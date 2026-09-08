import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock
from app.core.retriever import RetrieverReranker

def test_retriever_jina_fallback():
    async def run_test():
        mock_vector_store = MagicMock()
        doc_mock = MagicMock()
        doc_mock.page_content = "Sample chunk text"
        doc_mock.metadata = {"source": "test.txt"}
        
        mock_vector_store.asimilarity_search_with_score = AsyncMock(return_value=[(doc_mock, 0.42)])
        
        retriever = RetrieverReranker(mock_vector_store)
        retriever.async_client.post = AsyncMock(side_effect=Exception("API balance low"))
        
        results = await retriever.async_retrieve_and_rerank("test query", top_k=5, top_n=2)
        assert len(results) == 1
        assert results[0]["content"] == "Sample chunk text"
        assert results[0]["score"] == 0.42

    asyncio.run(run_test())


