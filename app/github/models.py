"""
Pydantic models for GitHub webhook payloads and API responses.
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class PRAction(StrEnum):
    OPENED = "opened"
    SYNCHRONIZE = "synchronize"
    REOPENED = "reopened"
    CLOSED = "closed"
    READY_FOR_REVIEW = "ready_for_review"


class ReviewSeverity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ReviewCategory(StrEnum):
    BUG = "bug"
    SECURITY = "security"
    PERFORMANCE = "performance"
    CODE_QUALITY = "code_quality"
    MEMORY_LEAK = "memory_leak"
    SUGGESTION = "suggestion"


# ─── GitHub Webhook Payload Models ───────────────────────────────────────────

class GitHubUser(BaseModel):
    login: str
    id: int
    type: str = "User"


class GitHubRepo(BaseModel):
    id: int
    name: str
    full_name: str
    private: bool
    default_branch: str = "main"
    language: str | None = None


class GitHubInstallation(BaseModel):
    id: int


class PRHead(BaseModel):
    ref: str
    sha: str
    repo: GitHubRepo | None = None


class GitHubPR(BaseModel):
    id: int
    number: int
    title: str
    body: str | None = None
    state: str
    draft: bool = False
    user: GitHubUser
    head: PRHead
    base: PRHead
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    html_url: str


class PRWebhookPayload(BaseModel):
    action: str
    number: int
    pull_request: GitHubPR
    repository: GitHubRepo
    installation: GitHubInstallation | None = None
    sender: GitHubUser


# ─── Review Output Models ─────────────────────────────────────────────────────

class CodeIssue(BaseModel):
    """A single issue found during code review."""
    category: ReviewCategory
    severity: ReviewSeverity
    title: str
    description: str
    file_path: str
    line_start: int | None = None
    line_end: int | None = None
    code_snippet: str | None = None
    fix_suggestion: str | None = None
    rule_id: str | None = None  # e.g. "B104", "semgrep-rule-id"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)

    @property
    def github_severity_label(self) -> str:
        mapping = {
            ReviewSeverity.CRITICAL: "🔴 Critical",
            ReviewSeverity.HIGH: "🟠 High",
            ReviewSeverity.MEDIUM: "🟡 Medium",
            ReviewSeverity.LOW: "🔵 Low",
            ReviewSeverity.INFO: "⚪ Info",
        }
        return mapping[self.severity]

    @property
    def category_emoji(self) -> str:
        mapping = {
            ReviewCategory.BUG: "🐛",
            ReviewCategory.SECURITY: "🔒",
            ReviewCategory.PERFORMANCE: "⚡",
            ReviewCategory.CODE_QUALITY: "✨",
            ReviewCategory.MEMORY_LEAK: "💧",
            ReviewCategory.SUGGESTION: "💡",
        }
        return mapping[self.category]


class ReviewSummary(BaseModel):
    """High-level summary of the entire PR review."""
    total_issues: int
    critical_count: int
    high_count: int
    medium_count: int
    low_count: int
    info_count: int
    security_issues: int
    bug_count: int
    has_blocking_issues: bool
    overall_assessment: str  # Short paragraph
    recommendation: str  # "APPROVE" | "REQUEST_CHANGES" | "COMMENT"


class PRReviewResult(BaseModel):
    """Complete review result for a PR."""
    pr_number: int
    repo_full_name: str
    commit_sha: str
    issues: list[CodeIssue]
    summary: ReviewSummary
    review_duration_ms: int
    model_used: str
    metadata: dict[str, Any] = Field(default_factory=dict)