"""
FastAPI application factory.

Creates and configures the FastAPI app with:
- Structured logging (structlog)
- CORS middleware
- Route registration
- Lifespan events (DB init, etc.)
"""
from __future__ import annotations

import logging

import structlog
import uvicorn
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.routes import health, webhook

settings = get_settings()

# ─── Logging setup ────────────────────────────────────────────────────────────

def _configure_logging() -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            (
                structlog.dev.ConsoleRenderer()
                if settings.APP_DEBUG
                else structlog.processors.JSONRenderer()
            ),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
    )
    logging.basicConfig(
        level=settings.LOG_LEVEL.upper(),
        format="%(message)s",
    )


_configure_logging()
logger = structlog.get_logger(__name__)


# ─── App factory ──────────────────────────────────────────────────────────────

def create_app() -> FastAPI:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info(
            "app.startup",
            env=settings.APP_ENV,
            model=settings.LLM_MODEL,
        )
        # Run DB migrations on startup in non-production
        if not settings.is_production:
            try:
                from app.db.session import run_migrations
                run_migrations()
            except Exception as exc:
                logger.warning("app.migrations.skipped", error=str(exc))
        yield
        logger.info("app.shutdown")

    app = FastAPI(
        title="AI Code Reviewer",
        description=(
            "GitHub App that reviews pull requests using LLM analysis "
            "and static analysis tools to detect bugs and security issues."
        ),
        version="1.0.0",
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        lifespan=lifespan,
    )

    # ── Middleware ────────────────────────────────────────────────────────────
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://github.com"],
        allow_methods=["POST", "GET"],
        allow_headers=["X-Hub-Signature-256", "X-GitHub-Event", "Content-Type"],
    )

    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            method=request.method,
            path=request.url.path,
            github_event=request.headers.get("X-GitHub-Event", ""),
        )
        response = await call_next(request)
        logger.info("http.request", status=response.status_code)
        return response

    # ── Exception handlers ────────────────────────────────────────────────────
    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.exception("http.unhandled_error", error=str(exc))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "Internal server error"},
        )

    # ── Routes ────────────────────────────────────────────────────────────────
    app.include_router(health.router)
    app.include_router(webhook.router)

    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=settings.APP_DEBUG,
        log_level=settings.LOG_LEVEL.lower(),
    )
