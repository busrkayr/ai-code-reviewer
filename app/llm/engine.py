"""
LLM Engine.

Orchestrates all Anthropic API calls for:
- Per-chunk code review
- PR-level summary generation
- Auto-fix suggestion generation

Includes retry logic, JSON parsing with fallback, and token usage tracking.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

import anthropic
import structlog
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.config import get_settings
from app.github.models import CodeIssue, ReviewCategory, ReviewSeverity
from app.llm.models import (
    LLMChunkResponse,
    LLMFixResponse,
    LLMRawIssue,
    LLMSummaryResponse,
)
from app.llm.prompts import (
    FIX_SYSTEM_PROMPT,
    SUMMARY_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_chunk_review_prompt,
    build_fix_prompt,
    build_summary_prompt,
)
from app.parser.chunk_extractor import ReviewChunk

logger = structlog.get_logger(__name__)
settings = get_settings()


class LLMEngine:
    """
    Wraps the Anthropic client and exposes high-level review operations.

    Usage:
        engine = LLMEngine()
        issues = await engine.review_chunks(chunks, pr_title, pr_body)
        summary = await engine.summarize(pr_title, issues, stats)
    """

    def __init__(self) -> None:
        self._client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
        self._model = settings.LLM_MODEL
        self._max_tokens = settings.LLM_MAX_TOKENS
        self.total_input_tokens = 0
        self.total_output_tokens = 0

    # ─── Public API ────────────────────────────────────────────────────────────

    def review_chunks(
        self,
        chunks: list[ReviewChunk],
        pr_title: str,
        pr_body: str,
        min_confidence: float = 0.6,
    ) -> list[CodeIssue]:
        """
        Review all diff chunks and return a deduplicated list of CodeIssues.

        Args:
            chunks: Prepared diff chunks from chunk_extractor.
            pr_title: PR title for context.
            pr_body: PR description for context.
            min_confidence: Issues below this confidence are dropped.

        Returns:
            Flat list of CodeIssue objects, deduplicated.
        """
        all_issues: list[CodeIssue] = []

        for chunk in chunks:
            chunk_label = chunk.file_path
            if chunk.total_chunks > 1:
                chunk_label += f" [{chunk.chunk_index + 1}/{chunk.total_chunks}]"

            logger.info("llm.review_chunk.start", file=chunk_label)
            t0 = time.monotonic()

            try:
                raw_response = self._call_review(chunk, pr_title, pr_body)
                parsed = self._parse_chunk_response(raw_response)
                issues = self._convert_issues(parsed.issues, chunk, min_confidence)
                all_issues.extend(issues)

                elapsed = int((time.monotonic() - t0) * 1000)
                logger.info(
                    "llm.review_chunk.done",
                    file=chunk_label,
                    issues_found=len(issues),
                    elapsed_ms=elapsed,
                )
            except Exception as exc:
                logger.error("llm.review_chunk.error", file=chunk_label, error=str(exc))

        return _deduplicate(all_issues)

    def summarize(
        self,
        pr_title: str,
        issues: list[CodeIssue],
        file_count: int,
        additions: int,
        deletions: int,
    ) -> LLMSummaryResponse:
        """Generate a PR-level summary from the collected issues."""
        issues_json = json.dumps(
            [
                {
                    "category": i.category,
                    "severity": i.severity,
                    "title": i.title,
                    "file": i.file_path,
                }
                for i in issues
            ],
            indent=2,
        )

        prompt = build_summary_prompt(
            pr_title, issues_json, file_count, additions, deletions
        )

        try:
            raw = self._call_api(
                system=SUMMARY_SYSTEM_PROMPT,
                user=prompt,
                max_tokens=512,
            )
            return self._parse_json_response(raw, LLMSummaryResponse)
        except Exception as exc:
            logger.error("llm.summarize.error", error=str(exc))
            return LLMSummaryResponse(
                overall_assessment="Review completed. Please check the inline comments.",
                recommendation="COMMENT",
                has_blocking_issues=any(
                    i.severity in (ReviewSeverity.CRITICAL, ReviewSeverity.HIGH)
                    for i in issues
                ),
            )

    def generate_fix(
        self,
        issue: CodeIssue,
        language: str,
    ) -> LLMFixResponse | None:
        """Generate an auto-fix suggestion for a specific issue."""
        if not issue.code_snippet:
            return None

        prompt = build_fix_prompt(
            file_path=issue.file_path,
            language=language,
            issue_title=issue.title,
            issue_description=issue.description,
            code_snippet=issue.code_snippet,
        )
        try:
            raw = self._call_api(
                system=FIX_SYSTEM_PROMPT,
                user=prompt,
                max_tokens=1024,
            )
            return self._parse_json_response(raw, LLMFixResponse)
        except Exception as exc:
            logger.error("llm.fix.error", error=str(exc))
            return None

    # ─── Private helpers ───────────────────────────────────────────────────────

    @retry(
        retry=retry_if_exception_type(anthropic.RateLimitError),
        wait=wait_exponential(multiplier=2, min=4, max=60),
        stop=stop_after_attempt(4),
    )
    def _call_api(
        self,
        system: str,
        user: str,
        max_tokens: int | None = None,
    ) -> str:
        """Make a single Anthropic API call and return the text response."""
        max_tokens = max_tokens or self._max_tokens

        message = self._client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )

        self.total_input_tokens += message.usage.input_tokens
        self.total_output_tokens += message.usage.output_tokens

        logger.debug(
            "llm.api.call",
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
            model=self._model,
        )

        return message.content[0].text

    def _call_review(
        self,
        chunk: ReviewChunk,
        pr_title: str,
        pr_body: str,
    ) -> str:
        user_prompt = build_chunk_review_prompt(chunk, pr_title, pr_body)
        return self._call_api(
            system=SYSTEM_PROMPT,
            user=user_prompt,
        )

    def _parse_chunk_response(self, raw: str) -> LLMChunkResponse:
        return self._parse_json_response(raw, LLMChunkResponse)

    def _parse_json_response(self, raw: str, model_class: type) -> Any:
        """
        Parse LLM text output as JSON into the given Pydantic model.

        Handles common LLM formatting issues:
        - Markdown code fences (```json ... ```)
        - Leading/trailing whitespace
        - Trailing commas (best-effort fix)
        """
        text = raw.strip()

        # Strip markdown fences
        fence_match = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", text)
        if fence_match:
            text = fence_match.group(1).strip()

        # Attempt direct parse
        try:
            data = json.loads(text)
            return model_class.model_validate(data)
        except json.JSONDecodeError:
            pass

        # Attempt to fix common trailing comma issue
        cleaned = re.sub(r",\s*([}\]])", r"\1", text)
        try:
            data = json.loads(cleaned)
            return model_class.model_validate(data)
        except (json.JSONDecodeError, Exception) as exc:
            logger.warning(
                "llm.json_parse.failed",
                model=model_class.__name__,
                error=str(exc),
                raw_preview=raw[:200],
            )
            return model_class()  # Return empty/default model

    def _convert_issues(
        self,
        raw_issues: list[LLMRawIssue],
        chunk: ReviewChunk,
        min_confidence: float,
    ) -> list[CodeIssue]:
        """Convert raw LLM issues to typed CodeIssue objects."""
        result: list[CodeIssue] = []

        for raw in raw_issues:
            if raw.confidence < min_confidence:
                logger.debug(
                    "llm.issue.low_confidence",
                    title=raw.title,
                    confidence=raw.confidence,
                )
                continue

            # Ensure file_path is populated
            file_path = raw.file_path or chunk.file_path

            result.append(CodeIssue(
                category=ReviewCategory(raw.category),
                severity=ReviewSeverity(raw.severity),
                title=raw.title,
                description=raw.description,
                file_path=file_path,
                line_start=raw.line_start,
                line_end=raw.line_end,
                code_snippet=raw.code_snippet,
                fix_suggestion=raw.fix_suggestion,
                rule_id=raw.rule_id,
                confidence=raw.confidence,
            ))

        return result


# ─── Deduplication ────────────────────────────────────────────────────────────

def _deduplicate(issues: list[CodeIssue]) -> list[CodeIssue]:
    """
    Remove duplicate issues based on (file, line, title) fingerprint.

    When a file is split into multiple chunks, the same issue can appear
    in overlapping sections.
    """
    seen: set[str] = set()
    unique: list[CodeIssue] = []

    for issue in issues:
        fingerprint = f"{issue.file_path}:{issue.line_start}:{issue.title.lower()[:40]}"
        if fingerprint not in seen:
            seen.add(fingerprint)
            unique.append(issue)

    removed = len(issues) - len(unique)
    if removed:
        logger.debug("llm.dedup", removed=removed, kept=len(unique))

    return unique