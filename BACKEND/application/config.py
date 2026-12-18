"""Central configuration. Everything is read from environment variables (see .env.example)."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PD_", env_file=".env", extra="ignore")

    env: str = "development"  # development | production | test
    database_url: str = f"sqlite:///{(BACKEND_DIR / 'data' / 'practicedesk.db').as_posix()}"
    storage_dir: str = str(BACKEND_DIR / "data" / "files")

    jwt_secret: str = "dev-only-change-me"
    jwt_expire_minutes: int = 60 * 8
    cors_origins: str = "http://localhost:3000"

    # Upload limits
    max_upload_mb: int = 25
    allowed_extensions: str = "pdf,png,jpg,jpeg"

    # Queue: "thread" (in-process worker pool), "celery" (Redis), "inline" (tests)
    queue_backend: str = "thread"
    redis_url: str = "redis://localhost:6379/0"
    worker_threads: int = 2
    max_retries: int = 3
    retry_base_seconds: float = 2.0
    max_ocr_jobs_per_firm: int = 2

    # Extraction
    native_min_chars: int = 40
    ocr_dpi: int = 150
    ocr_review_threshold: float = 0.85
    ocr_engine: str = "auto"  # auto | tesseract | rapidocr | none

    # Embeddings / retrieval
    embedding_backend: str = "st"  # st (sentence-transformers) | hash (deterministic, tests)
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    retrieval_version: str = "r1"
    cache_ttl_seconds: int = 900
    cache_max_entries_per_client: int = 200
    min_evidence_score: float = 0.28

    # LLM (optional). Without a key the extractive answerer is used.
    llm_provider: str = "none"  # none | anthropic
    anthropic_api_key: str = ""
    llm_model: str = "claude-opus-5-5"

    enable_fault_injection: bool = False

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def extension_set(self) -> set[str]:
        return {e.strip().lower() for e in self.allowed_extensions.split(",")}


@lru_cache
def get_settings() -> Settings:
    return Settings()

