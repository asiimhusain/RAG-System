from datetime import date
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import List, Optional, Dict, Any, Literal

class RetrievalFilters(BaseModel):
    knowledge_base_id: Optional[str] = Field(default=None, pattern=r"^(default|[a-f0-9]{32})$")
    folder: Optional[str] = Field(default=None, max_length=200)
    source_file: Optional[str] = Field(default=None, min_length=1, max_length=255)
    document_id: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    category: Optional[str] = Field(default=None, min_length=1, max_length=100)
    version: Optional[int] = Field(default=None, ge=1)
    media_type: Optional[str] = Field(default=None, max_length=32)
    sheet: Optional[str] = Field(default=None, max_length=255)
    slide: Optional[int] = Field(default=None, ge=1)
    page: Optional[int] = Field(default=None, ge=1)
    date_from: Optional[date] = None
    date_to: Optional[date] = None

    @model_validator(mode="after")
    def check_dates(self):
        if self.folder is not None and self.knowledge_base_id is None:
            raise ValueError("folder requires knowledge_base_id")
        if self.version is not None and not self.source_file and not self.document_id:
            raise ValueError("version requires source_file or document_id")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from cannot be after date_to")
        return self

    def conditions(self):
        conditions = [(key, "eq", value) for key in ("knowledge_base_id","folder","source_file", "document_id", "category", "media_type", "sheet", "slide")
                      if (value := getattr(self, key)) is not None]
        if self.version is not None:
            conditions.append(("document_version", "eq", self.version))
        if self.page is not None:
            conditions += [("page_start", "lte", self.page), ("page_end", "gte", self.page)]
        if self.date_from:
            conditions.append(("document_date", "gte", int(self.date_from.strftime("%Y%m%d"))))
        if self.date_to:
            conditions.append(("document_date", "lte", int(self.date_to.strftime("%Y%m%d"))))
        return conditions


Architecture = Literal["auto","hybrid","self_rag","corrective_rag","adaptive_rag","agentic_rag","graph_rag","raptor","multi_hop","fusion_rag","sql_rag","temporal_rag"]


class QueryRequest(BaseModel):
    architecture: Architecture = "auto"
    memory_mode: Literal["auto","session","global","off"] = "auto"
    external_tools: bool = False
    research_mode: Literal["fast","balanced","deep"] = "fast"
    generation_model: Optional[str] = Field(default=None, max_length=150)
    document_ids: List[str] = Field(default_factory=list, max_length=5)
    compare_documents: bool = False
    progress: bool = False
    regenerate: bool = False
    voice_mode: bool = False

    @field_validator("document_ids")
    @classmethod
    def valid_document_ids(cls, values):
        import re
        if len(set(values)) != len(values) or any(not re.fullmatch(r"[a-f0-9]{64}", v) for v in values):
            raise ValueError("Select unique managed document IDs")
        return values

    query: str = Field(min_length=1, max_length=20000)
    top_k: Optional[int] = Field(default=None, ge=1, le=50)
    top_n: Optional[int] = Field(default=None, ge=1, le=20)
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    filters: Optional[RetrievalFilters] = None

    @field_validator("query")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Query cannot be blank")
        return value.strip()

    @model_validator(mode="after")
    def retrieval_limits(self):
        if self.compare_documents and len(self.document_ids) != 2:
            raise ValueError("Comparison requires exactly two documents")
        if self.document_ids and self.filters and (self.filters.document_id or self.filters.source_file or self.filters.version):
            raise ValueError("Document picker cannot be combined with filename, version or exact ID filters")
        if self.top_n is not None and self.top_k is not None and self.top_n > self.top_k:
            raise ValueError("top_n cannot exceed top_k")
        return self

class DocumentChunk(BaseModel):
    content: str
    metadata: Dict[str, Any]
    score: Optional[float] = None

class QueryResponse(BaseModel):
    message_id: Optional[int] = None
    query: str
    answer: str
    sources: List[DocumentChunk]
    session_id: str
    query_analysis: Optional[Dict[str, Any]] = None

class StatusResponse(BaseModel):
    status: str
    document_count: int
    chroma_mode: str
    embedding_model: str

class ChatSession(BaseModel):
    id: str
    title: str
    created_at: str

class MemorySettingsRequest(BaseModel):
    enabled: bool
    cross_session: bool


class MemoryPreferenceRequest(BaseModel):
    text: str = Field(min_length=1,max_length=500)


class ChatMessage(BaseModel):
    helpful: Optional[bool] = None
    query_analysis: Optional[Dict[str, Any]] = None
    id: int
    role: str
    content: str
    sources: List[DocumentChunk]
    created_at: str

class RenameSessionRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)

    @field_validator("title")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Title cannot be blank")
        return value.strip()

