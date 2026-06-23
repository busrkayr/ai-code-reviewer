"""
Application configuration.

All settings are loaded from environment variables (or .env file).
Access settings via the cached `get_settings()` function.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── GitHub App ────────────────────────────────────────────────────────────
    GITHUB_APP_ID: int
    GITHUB_PRIVATE_KEY: str
    GITHUB_WEBHOOK_SECRET: str

    # ── Anthropic LLM ─────────────────────────────────────────────────────────
    ANTHROPIC_API_KEY: str
    LLM_MODEL: str = "claude-opus-4-20250514"
    LLM_MAX_TOKENS: int = 4096

    # ── Database ──────────────────────────────────────────────────────────────
    DATABASE_URL: str = "postgresql+asyncpg://postgres:password@localhost:5432/code_reviewer"
    SYNC_DATABASE_URL: str = "postgresql://postgres:password@localhost:5432/code_reviewer"

    # ── Redis / Celery ────────────────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    # ── Application ───────────────────────────────────────────────────────────
    APP_ENV: str = "development"
    APP_DEBUG: bool = False
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    LOG_LEVEL: str = "INFO"

    # ── Review settings ───────────────────────────────────────────────────────
    MAX_DIFF_LINES: int = 2000
    SKIP_PATTERNS: str = "*.lock,*.min.js,*.min.css,vendor/**,node_modules/**"
    SECURITY_SEVERITY_THRESHOLD: str = "MEDIUM"
    AUTO_FIX_SUGGESTIONS: bool = True

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()