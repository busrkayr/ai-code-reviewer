"""
SQLAlchemy veritabanı modelleri.

İki tablo:
  - reviews  : Her PR review'ının özeti ve tüm issue'ların JSON hali
  - issues   : Her issue için ayrı satır (filtreleme ve analitik için)
"""
from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ReviewRecord(Base):
    """
    Tamamlanmış bir PR review'ının kayıt satırı.

    issues_json: Tüm CodeIssue listesinin JSON hali (arama gerekmez,
                 sadece görüntüleme/export için saklanır).
    """
    __tablename__ = "reviews"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )

    # ── PR bilgisi ────────────────────────────────────────────────────────────
    repo_full_name: Mapped[str] = mapped_column(String(256), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)

    # ── Review sonucu ─────────────────────────────────────────────────────────
    model_used: Mapped[str] = mapped_column(String(128), nullable=False)
    recommendation: Mapped[str] = mapped_column(String(32), nullable=False)
    has_blocking_issues: Mapped[bool] = mapped_column(Boolean, default=False)

    # ── Sayımlar ─────────────────────────────────────────────────────────────
    total_issues: Mapped[int] = mapped_column(Integer, default=0)
    critical_count: Mapped[int] = mapped_column(Integer, default=0)
    high_count: Mapped[int] = mapped_column(Integer, default=0)
    medium_count: Mapped[int] = mapped_column(Integer, default=0)
    low_count: Mapped[int] = mapped_column(Integer, default=0)
    info_count: Mapped[int] = mapped_column(Integer, default=0)

    # ── Performans ────────────────────────────────────────────────────────────
    review_duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    llm_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    llm_output_tokens: Mapped[int] = mapped_column(Integer, default=0)

    # ── JSON blob'lar ─────────────────────────────────────────────────────────
    issues_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # ── Zaman ────────────────────────────────────────────────────────────────
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # ── İlişki ────────────────────────────────────────────────────────────────
    issues: Mapped[list["IssueRecord"]] = relationship(
        "IssueRecord",
        back_populates="review",
        cascade="all, delete-orphan",
        lazy="select",
    )

    # ── İndeksler ────────────────────────────────────────────────────────────
    __table_args__ = (
        Index("ix_reviews_repo_pr", "repo_full_name", "pr_number"),
        Index("ix_reviews_created_at", "created_at"),
        Index("ix_reviews_recommendation", "recommendation"),
    )

    def __repr__(self) -> str:
        return (
            f"<ReviewRecord repo={self.repo_full_name} "
            f"pr={self.pr_number} issues={self.total_issues}>"
        )


class IssueRecord(Base):
    """
    Tek bir issue'nun kayıt satırı.

    ReviewRecord'a bağlıdır. Severity/category/file bazında
    filtreleme ve analitik sorgular için normalize edilmiş.
    """
    __tablename__ = "issues"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )

    # ── İlişki ────────────────────────────────────────────────────────────────
    review_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("reviews.id", ondelete="CASCADE"),
        nullable=False,
    )
    review: Mapped["ReviewRecord"] = relationship(
        "ReviewRecord",
        back_populates="issues",
    )

    # ── PR bilgisi (hızlı sorgular için denormalize) ──────────────────────────
    repo_full_name: Mapped[str] = mapped_column(String(256), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)

    # ── Issue detayı ─────────────────────────────────────────────────────────
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    line_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)

    # ── Zaman ────────────────────────────────────────────────────────────────
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # ── İndeksler ────────────────────────────────────────────────────────────
    __table_args__ = (
        Index("ix_issues_review_id", "review_id"),
        Index("ix_issues_severity", "severity"),
        Index("ix_issues_category", "category"),
        Index("ix_issues_repo_pr", "repo_full_name", "pr_number"),
        Index("ix_issues_file_path", "file_path"),
    )

    def __repr__(self) -> str:
        return (
            f"<IssueRecord {self.severity.upper()} "
            f"{self.category} {self.file_path}:{self.line_start}>"
        )
