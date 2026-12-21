"""All settings come from environment variables (or a local .env file)."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from docksmith.db.url import to_asyncpg_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "docksmith"
    # No default on purpose: if APP_ENV is missing, the app refuses to start.
    app_env: Literal["local", "ci", "production"]
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_file: Path = Path("data/sample_records.json")
    database_url: str = "postgresql+asyncpg://localhost:5432/docksmith"
    git_sha: str = "development"

    # LLM gateway (Day 8). Keys default to empty so tests and CI never need them.
    gemini_api_key: str = ""
    groq_api_key: str = ""
    llm_primary_model: str = "gemini-3.8-flash"
    llm_fallback_model: str = "openai/gpt-oss-20b"
    # Both providers speak the OpenAI API, so any compatible server works (Ollama, a test fake).
    llm_primary_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    llm_fallback_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 30.0
    usd_inr: float = 95.0  # rupees per US dollar, for cost estimates
    prompts_dir: Path = Path("prompts")

    # Queue and worker (Day 10). One Redis; the worker is a second process running the same code.
    redis_url: str = "redis://localhost:6379"
    manifest_file: Path = Path("data/manifest.jsonl")
    admin_token: str = ""  # whoever sends this in X-Admin-Token may start an ingestion
    worker_in_api: bool = False  # True where no separate worker service exists (free hosting)
    ingest_concurrency: int = 2  # documents a worker handles at the same time
    ingest_rpm: float = 12.0  # model calls per minute, shared by those documents
    ingest_job_timeout: int = 60  # seconds; a longer job is stopped and tried again
    ingest_max_tries: int = 3

    # Chunking (Day 11). Two strategies: fixed (token window) and structure (headings/blocks).
    chunk_strategy: str = "structure"
    chunk_tokens: int = 400
    chunk_overlap: int = 60

    # Embeddings (Day 12). The Gemini key is used unless EMBED_API_KEY is set.
    embed_model: str = "gemini-embedding-001"
    embed_dims: int = 768  # the model makes 3072 numbers; we keep the first 768
    embed_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    embed_api_key: str = ""
    embed_batch: int = 16  # texts per request
    embed_tpm: int = 25000  # tokens a minute (the free limit is a little higher)

    # Vector search & HNSW (Day 13).
    vector_dims: int = 384
    hnsw_ef_search: int = 40

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_db_url(cls, v: str) -> str:
        return to_asyncpg_url(v)

    @field_validator("git_sha", mode="before")
    @classmethod
    def _resolve_git_sha(cls, v: str | None) -> str:
        if not v or v == "development":
            render_commit = os.getenv("RENDER_GIT_COMMIT")
            if render_commit:
                return render_commit
        return v or "development"


@lru_cache
def get_settings() -> Settings:
    """Build the settings once and reuse them."""
    return Settings()
