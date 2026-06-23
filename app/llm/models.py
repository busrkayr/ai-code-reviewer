"""
Pydantic models for LLM JSON responses.

These are intentionally permissive (all fields optional with defaults)
because LLM output can be inconsistent. Validation errors are caught and
logged rather than propagated.
"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class LLMRawIssue(BaseModel):
    """Raw issue as returned by the LLM — lenient validation."""

    category: str = "code_quality"
    severity: str = "low"
    title: str = "Unnamed issue"
    description: str = ""
    file_path: str = ""
    line_start: int | None = None
    line_end: int | None = None
    code_snippet: str | None = None
    fix_suggestion: str | None = None
    rule_id: str | None = None
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        valid = {
            "security", "bug", "memory_leak",
            "performance", "code_quality", "suggestion",
        }
        return v if v in valid else "code_quality"

    @field_validator("severity")
    @classmethod
    def validate_severity(cls, v: str) -> str:
        valid = {"critical", "high", "medium", "low", "info"}
        return v if v in valid else "low"

    @field_validator("confidence")
    @classmethod
    def clamp_confidence(cls, v: float) -> float:
        return max(0.0, min(1.0, v))


class LLMChunkResponse(BaseModel):
    """Full response for a single diff chunk review."""
    issues: list[LLMRawIssue] = Field(default_factory=list)
    file_summary: str = ""


class LLMSummaryResponse(BaseModel):
    """Overall PR summary response from LLM."""
    overall_assessment: str = "Review complete."
    recommendation: str = "COMMENT"
    has_blocking_issues: bool = False

    @field_validator("recommendation")
    @classmethod
    def validate_recommendation(cls, v: str) -> str:
        valid = {"APPROVE", "COMMENT", "REQUEST_CHANGES"}
        return v.upper() if v.upper() in valid else "COMMENT"


class LLMFixResponse(BaseModel):
    """Auto-fix suggestion from LLM."""
    fixed_code: str = ""
    explanation: str = ""
    breaking_change: bool = False