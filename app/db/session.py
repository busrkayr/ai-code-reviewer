"""
Veritabanı session yönetimi.

İçerir:
  - Async SQLAlchemy engine ve session factory
  - Alembic migration çalıştırıcı (dev ortamı için)
  - PRReviewResult kaydetme helper'ı
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncGenerator

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.db.models import Base, IssueRecord, ReviewRecord
from app.github.models import PRReviewResult

logger = structlog.get_logger(__name__)
settings = get_settings()


# ─── Engine ───────────────────────────────────────────────────────────────────

engine = create_async_engine(
    settings.DATABASE_URL,
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True,     # Stale bağlantıları otomatik yenile
    echo=settings.APP_DEBUG,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


# ─── Context manager ──────────────────────────────────────────────────────────

@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Dependency injection ve manuel kullanım için session context manager.

    Kullanım:
        async with get_session() as session:
            result = await session.execute(select(ReviewRecord))
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# ─── FastAPI Dependency ───────────────────────────────────────────────────────

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI route'larında Depends() ile kullanım için."""
    async with get_session() as session:
        yield session


# ─── Migration ────────────────────────────────────────────────────────────────

def run_migrations() -> None:
    """
    Alembic migration'larını senkron olarak çalıştırır.

    Sadece geliştirme ortamında veya uygulama başlangıcında kullanılır.
    Production'da migration'lar ayrı bir CI/CD adımında çalışmalıdır.
    """
    import alembic.command
    import alembic.config

    alembic_cfg = alembic.config.Config("alembic.ini")
    alembic.command.upgrade(alembic_cfg, "head")
    logger.info("db.migrations.completed")


async def create_tables() -> None:
    """
    Alembic olmadan tabloları doğrudan oluşturur.
    Sadece test ortamı veya ilk kurulum için uygundur.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("db.tables.created")


# ─── Persistence ──────────────────────────────────────────────────────────────

async def save_review_result(result: PRReviewResult) -> str:
    """
    Tamamlanmış bir PR review'ını ve tüm issue'larını veritabanına yazar.

    Args:
        result: ReviewBuilder'dan dönen PRReviewResult nesnesi.

    Returns:
        Oluşturulan ReviewRecord'un UUID'si.
    """
    async with get_session() as session:
        # ── ReviewRecord ──────────────────────────────────────────────────────
        review = ReviewRecord(
            repo_full_name=result.repo_full_name,
            pr_number=result.pr_number,
            commit_sha=result.commit_sha,
            model_used=result.model_used,
            recommendation=result.summary.recommendation,
            has_blocking_issues=result.summary.has_blocking_issues,
            total_issues=result.summary.total_issues,
            critical_count=result.summary.critical_count,
            high_count=result.summary.high_count,
            medium_count=result.summary.medium_count,
            low_count=result.summary.low_count,
            info_count=result.summary.info_count,
            review_duration_ms=result.review_duration_ms,
            llm_input_tokens=result.metadata.get("llm_input_tokens", 0),
            llm_output_tokens=result.metadata.get("llm_output_tokens", 0),
            issues_json=[i.model_dump(mode="json") for i in result.issues],
            metadata_json=result.metadata,
        )
        session.add(review)

        # ── IssueRecord (her issue için ayrı satır) ───────────────────────────
        for issue in result.issues:
            session.add(IssueRecord(
                review_id=review.id,
                repo_full_name=result.repo_full_name,
                pr_number=result.pr_number,
                category=issue.category.value,
                severity=issue.severity.value,
                title=issue.title,
                description=issue.description,
                file_path=issue.file_path,
                line_start=issue.line_start,
                line_end=issue.line_end,
                rule_id=issue.rule_id,
                confidence=issue.confidence,
            ))

    logger.info(
        "db.review.saved",
        review_id=review.id,
        repo=result.repo_full_name,
        pr=result.pr_number,
        issues=result.summary.total_issues,
    )
    return review.id


async def get_review_by_pr(
    repo_full_name: str,
    pr_number: int,
    limit: int = 10,
) -> list[ReviewRecord]:
    """
    Belirli bir PR'ın geçmiş review kayıtlarını getirir.
    En yeni önce sıralı döner.
    """
    from sqlalchemy import select

    async with get_session() as session:
        stmt = (
            select(ReviewRecord)
            .where(
                ReviewRecord.repo_full_name == repo_full_name,
                ReviewRecord.pr_number == pr_number,
            )
            .order_by(ReviewRecord.created_at.desc())
            .limit(limit)
        )
        rows = await session.execute(stmt)
        return list(rows.scalars().all())


async def health_check_db() -> bool:
    """
    Veritabanı bağlantısını test eder.
    Readiness probe'da kullanılır.
    """
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.error("db.health_check.failed", error=str(exc))
        return False
