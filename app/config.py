from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "dev"
    log_level: str = "INFO"
    api_port: int = 8000

    database_url: str = "postgresql+psycopg://robotic:robotic@localhost:5432/robotic"
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-flash-lite-latest"
    max_tokens_per_job: int = 6000
    llm_timeout_seconds: int = 45
    llm_max_retries: int = 3
    max_document_bytes: int = 20 * 1024 * 1024
    # Rough blended USD per 1M tokens for dashboard estimates only (not billing).
    llm_cost_usd_per_1m_tokens: float = 0.075
    block_private_document_hosts: bool = True
    # When True (default), use Mozilla CA bundle via certifi for outbound document HTTPS.
    # Set to False only for local demos if a host has a broken chain (not for production).
    document_fetch_ssl_verify: bool = True
    # Per-job JSON written here (API + worker) with queue/status hints. Empty string disables.
    job_progress_file_dir: str = "results/job_progress"
    # Optional public API origin for absolute URLs inside progress files (e.g. http://localhost:8000).
    public_api_base_url: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
