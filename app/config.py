import os
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator
from pathlib import Path
from typing import Literal

class Settings(BaseSettings):
    # API Keys (loaded from .env or environment)
    OPENAI_API_KEY: str = ""
    OPENAI_API_KEY_2: str = ""
    OPENAI_BASE_URL: str = "https://openrouter.ai/api/v1"
    JINA_API_KEY: str = ""
    JINA_API_KEY_2: str = ""
    PINECONE_API_KEY: str = ""
    PINECONE_INDEX: str = "rag-system"
    PINECONE_NAMESPACE: str = "rag-system"
    PINECONE_DIMENSION: int = Field(default=1024, ge=1, le=20000)
    PINECONE_CLOUD: Literal["aws", "gcp"] = "aws"
    PINECONE_REGION: str = "us-east-1"
    PINECONE_CREATE_TIMEOUT_SECONDS: int = Field(default=180, ge=30, le=600)
    APP_PRODUCTION: bool = False
    APP_ADMIN_USERNAME: str = "admin"
    APP_ADMIN_PASSWORD: str = ""  # Local-only development default is adminpass.
    # Exact browser origins allowed to submit chat queries cross-origin.
    PORTFOLIO_WIDGET_ORIGINS: str = "https://www.asimhusain.me,https://asimhusain.me"
    # Opt in only when Docker publishes this container on host loopback.
    APP_DOCKER_LOOPBACK: bool = False
    APP_DOCKER_GATEWAY_IP: str = "172.17.0.1"
    MAX_UPLOAD_BYTES: int = 20 * 1024 * 1024
    MAX_DOCUMENT_CHARS: int = 2_000_000
    
    # ElevenLabs Voice API
    ELEVENLABS_API_KEY: str = ""
    ELEVENLABS_VOICE_ID: str = "21m00Tcm4TlvDq8ikWAM"
    
    # Sarvam Bulbul v4 Flash TTS (Indian English female persona by default).
    SARVAM_API_KEY: str = ""
    SARVAM_API_KEY_2: str = ""
    SARVAM_API_KEY_3: str = ""
    SARVAM_MODEL: str = "bulbul:v4-flash"
    SARVAM_VOICE: str = "simran_enhi_customer"
    SARVAM_LANGUAGE_CODE: str = "en-IN"
    
    # Models
    EMBEDDING_MODEL: str = "jina-embeddings-v5-text-small"
    RERANKER_MODEL: str = "jina-reranker-v2-base-multilingual"
    GENERATION_MODEL: str = "openai/gpt-4o-mini"
    
    # Phase 2: optional structured LLM query planner, using the existing provider.
    QUERY_PLANNER_ENABLED: bool = True
    QUERY_PLANNER_COMPLEX_ONLY: bool = True
    QUERY_PLANNER_MODEL: str = ""
    QUERY_PLANNER_TIMEOUT_SECONDS: float = Field(default=8.0, gt=0, le=30)
    QUERY_MAX_VARIANTS: int = Field(default=6, ge=2, le=8)
    QUERY_BRANCH_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=30)

    # Chunking
    CHUNK_SIZE: int = 500
    CHUNK_OVERLAP: int = 50
    
    # Phase 3: adaptive document ingestion (legacy CHUNK_SIZE remains for older indexes).
    DOCUMENT_CHUNK_TARGET_TOKENS: int = Field(default=150, ge=32, le=600)
    DOCUMENT_CHUNK_MAX_TOKENS: int = Field(default=280, ge=64, le=800)
    DOCUMENT_CHUNK_MAX_BYTES: int = Field(default=1800, ge=256, le=6000)
    DOCUMENT_PARENT_TARGET_TOKENS: int = Field(default=520, ge=128, le=2000)
    DOCUMENT_SEMANTIC_EMBEDDINGS: bool = True
    DOCUMENT_SEMANTIC_MAX_UNITS: int = Field(default=96, ge=2, le=256)
    DOCUMENT_SEMANTIC_THRESHOLD: float = Field(default=0.45, ge=0, le=1)

    # Phase 4: multimodal ingestion. Website downloads are opt-in by exact host.
    MULTIMODAL_VISION_ENABLED: bool = True
    MULTIMODAL_VISION_MODEL: str = ""
    MULTIMODAL_MAX_PDF_ANALYSIS_PAGES: int = Field(default=150, ge=1, le=1000)
    MULTIMODAL_MAX_VISUALS: int = Field(default=8, ge=1, le=20)
    MULTIMODAL_TESSERACT_PATH: str = ""
    MULTIMODAL_OCR_LANGUAGES: str = "eng"
    MULTIMODAL_WHISPER_MODEL_PATH: str = ""
    MULTIMODAL_FFMPEG_PATH: str = ""
    MULTIMODAL_FFPROBE_PATH: str = ""
    MULTIMODAL_MAX_MEDIA_SECONDS: int = Field(default=600, ge=1, le=1800)
    MULTIMODAL_WEBSITE_HOSTS: str = ""

    # Phase 5: bounded, read-only architecture execution.
    RAG_ARCHITECTURES_ENABLED: bool = True
    RAG_REFLECTION_ENABLED: bool = True
    RAG_REFLECTION_TIMEOUT_SECONDS: float = Field(default=15.0, gt=0, le=40)
    RAG_MAX_RETRIEVAL_ROUNDS: int = Field(default=2, ge=1, le=3)
    RAG_ARCHITECTURE_MAX_RECORDS: int = Field(default=2000, ge=50, le=10000)
    RAG_SQL_MAX_ROWS: int = Field(default=20000, ge=1, le=100000)
    RAG_EVIDENCE_COVERAGE: float = Field(default=.55, ge=0, le=1)

    # Phase 6: owner-controlled local memory and opt-in remote semantic vectors.
    MEMORY_ENABLED: bool = True
    MEMORY_REMOTE_EMBEDDINGS: bool = False
    MEMORY_CONTEXT_BYTES: int = Field(default=12000, ge=2000, le=40000)
    MEMORY_SUMMARY_BYTES: int = Field(default=2400, ge=500, le=8000)
    MEMORY_RECENT_MESSAGES: int = Field(default=8, ge=2, le=20)
    MEMORY_RECALL_ITEMS: int = Field(default=4, ge=1, le=10)
    MEMORY_MAX_ITEMS: int = Field(default=2000, ge=50, le=10000)
    MEMORY_DENSE_CANDIDATES: int = Field(default=32, ge=1, le=64)
    MEMORY_EMBED_TIMEOUT: float = Field(default=8.0, gt=0, le=30)
    MEMORY_DENSE_MIN_SIMILARITY: float = Field(default=.45, ge=0, le=1)

    # Phase 7: claim-level evidence guard, strict citation/quote validation.
    GROUNDING_ENABLED: bool = True
    GROUNDING_MAX_REVISIONS: int = Field(default=1, ge=0, le=2)
    GROUNDING_MAX_CLAIMS: int = Field(default=24, ge=5, le=40)
    GROUNDING_REVIEW_TIMEOUT: float = Field(default=15.0, gt=0, le=40)
    GROUNDING_MIN_RERANK_SCORE: float = Field(default=.05, ge=0, le=1)
    GROUNDING_CALIBRATION_MIN_SAMPLES: int = Field(default=20, ge=5, le=1000)
    GROUNDING_STALE_DAYS: int = Field(default=365, ge=30, le=3650)

    # Phase 8: bounded read-only tool agent for indexed local knowledge.
    AGENT_ENABLED: bool = True
    AGENT_MODEL_PLANNER: bool = True
    AGENT_MAX_STEPS: int = Field(default=5, ge=1, le=8)
    AGENT_STEP_TIMEOUT: float = Field(default=18.0, gt=0, le=45)
    AGENT_PLAN_TIMEOUT: float = Field(default=8.0, gt=0, le=30)
    AGENT_TOTAL_TIMEOUT: float = Field(default=65.0, gt=0, le=150)
    # Phase 9: persistent knowledge catalog and opt-in scheduled source sync.
    KNOWLEDGE_FRESHNESS_DAYS: int = Field(default=365, ge=1, le=3650)
    KNOWLEDGE_GRAPH_RECORDS: int = Field(default=150, ge=10, le=500)
    KNOWLEDGE_SYNC_ENABLED: bool = False
    KNOWLEDGE_SYNC_POLL_SECONDS: int = Field(default=30, ge=5, le=300)
    KNOWLEDGE_GITHUB_TOKEN: str = ""
    KNOWLEDGE_GOOGLE_DRIVE_TOKEN: str = ""
    KNOWLEDGE_GOOGLE_CLIENT_ID: str = ""
    KNOWLEDGE_GOOGLE_CLIENT_SECRET: str = ""
    KNOWLEDGE_GOOGLE_REFRESH_TOKEN: str = ""
    # JSON mapping of administrator-approved SQLite source names to path/table.
    KNOWLEDGE_SQLITE_SOURCES: str = "{}"
    KNOWLEDGE_SQLITE_MAX_ROWS: int = Field(default=5000, ge=1, le=20000)

    # Phase 10: bounded caches, model routing, local embeddings and durable jobs.
    PERF_CACHE_ENABLED: bool = True
    PERF_RESPONSE_CACHE: bool = True
    PERF_CACHE_ENTRIES: int = Field(default=128, ge=8, le=512)
    PERF_CACHE_TTL_SECONDS: int = Field(default=45, ge=1, le=600)
    PERF_MAX_CONNECTIONS: int = Field(default=32, ge=2, le=100)
    PERF_KEEPALIVE_CONNECTIONS: int = Field(default=12, ge=1, le=50)
    PERF_EMBED_BATCH_SIZE: int = Field(default=32, ge=1, le=64)
    PERF_EMBED_CONCURRENCY: int = Field(default=4, ge=1, le=8)
    PERF_CONTEXT_WINDOW: int = Field(default=16384, ge=2048, le=200000)
    PERF_MAX_OUTPUT_TOKENS: int = Field(default=1500, ge=300, le=8000)
    PERF_ECONOMY_MODEL: str = ""
    PERF_FALLBACK_MODELS: str = ""
    PERF_MODEL_PRICES: str = "{}"
    PERF_GENERATION_TIMEOUT: float = Field(default=30, ge=5, le=90)
    PERF_FAST_TTFT_TIMEOUT_SECONDS: float = Field(default=3.0, ge=1.0, le=8.0)
    PERF_LOCAL_EMBEDDING_PATH: str = ""
    PERF_PREWARM_QUERY_STACK: bool = True
    PERF_PERSISTENT_JOBS: bool = True
    PERF_JOB_POLL_SECONDS: int = Field(default=5, ge=1, le=60)
    PERF_JOB_MAX_PENDING: int = Field(default=64, ge=1, le=200)

    # Phase 11: local evaluation, bounded monitoring and explicit cost data.
    EVAL_ENABLED: bool = True
    EVAL_MAX_REQUESTS: int = Field(default=5000, ge=100, le=50000)
    EVAL_MAX_BENCHMARKS: int = Field(default=1000, ge=10, le=10000)
    EVAL_TRUST_PROVIDER_COST_USD: bool = False
    EVAL_STREAM_USAGE: bool = False
    EVAL_SERVICE_PRICES: str = "{}"

    # Phase 12 security and reliability
    SECURITY_RATE_LIMIT: bool = True
    SECURITY_API_PER_MINUTE: int = Field(default=240, ge=10, le=5000)
    SECURITY_QUERY_PER_MINUTE: int = Field(default=30, ge=1, le=1000)
    SECURITY_UPLOAD_PER_MINUTE: int = Field(default=20, ge=1, le=200)
    SECURITY_AUTH_PER_MINUTE: int = Field(default=20, ge=1, le=200)
    SECURITY_PROMPT_SCREEN: bool = True
    SECURITY_PII_MASKING: bool = True
    SECURITY_ALLOW_UNMASKED_VISION: bool = False
    SECURITY_SCAN_UPLOADS: bool = True
    SECURITY_CLAMSCAN_PATH: str = ""
    SECURITY_ALLOWED_TOOLS: str = "*"
    SECURITY_AUDIT_ENABLED: bool = True
    SECURITY_AUDIT_MAX_ROWS: int = Field(default=10000, ge=100, le=100000)
    SECURITY_REQUIRE_HTTPS: bool = True
    SECURITY_OFFLINE_LOCK: bool = True
    SECURITY_VAULT_FILE: str = ""
    SECURITY_VAULT_KEY: str = ""

    # Retrieval
    RETRIEVAL_TOP_K: int = 12
    RERANK_TOP_N: int = 3
    RERANK_TIMEOUT_SECONDS: float = Field(default=2.5, gt=0, le=30)
    RETRIEVAL_CONTEXT_CHARS: int = Field(default=1200, ge=500, le=8000)
    RETRIEVAL_MMR_DIVERSITY: float = Field(default=0.25, ge=0, le=0.9)
    
    APP_SERVERLESS: bool = os.getenv("VERCEL") == "1"
    TURSO_DATABASE_URL: str = ""
    TURSO_AUTH_TOKEN: str = ""
    CRON_SECRET: str = ""

    # Directories (Auto-detects Azure App Service persistent storage /home/data or local data/)
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    DATA_DIR: Path = Path(os.getenv("DATA_DIR", "/home/data")) if os.getenv("WEBSITE_SITE_NAME") else BASE_DIR / "data"
    UPLOAD_DIR: Path = DATA_DIR / "uploads"
    DB_DIR: Path = DATA_DIR / "db"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @model_validator(mode="after")
    def resolve_paths(self):
        if self.APP_SERVERLESS:
            from tempfile import gettempdir

            self.DATA_DIR = Path(gettempdir()) / "rag-pipeline"
            self.APP_PRODUCTION = True
            self.PERF_PERSISTENT_JOBS = True
            # Leave room for multipart metadata within Vercel's default 4.5 MB cap.
            self.MAX_UPLOAD_BYTES = min(self.MAX_UPLOAD_BYTES, 4_000_000)
        if "UPLOAD_DIR" not in self.model_fields_set:
            self.UPLOAD_DIR = self.DATA_DIR / "uploads"
        if "DB_DIR" not in self.model_fields_set:
            self.DB_DIR = self.DATA_DIR / "db"
        if self.SECURITY_VAULT_FILE:
            from app.core.security_crypto import vault_read
            if not self.SECURITY_VAULT_KEY:raise ValueError("SECURITY_VAULT_KEY is required when a vault is configured.")
            for key,value in vault_read(self.SECURITY_VAULT_FILE,self.SECURITY_VAULT_KEY).items():setattr(self,key,value)
        return self

settings = Settings()

# Scripts also import settings without running the ASGI lifespan.
if not settings.APP_SERVERLESS:
    settings.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    settings.DB_DIR.mkdir(parents=True, exist_ok=True)

