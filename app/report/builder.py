"""
Report builder.

Orchestrates the full review pipeline:
1. Parse diff
2. Extract chunks
3. Run LLM review
4. Run static analysis (Bandit + Semgrep)
5. Aggregate and deduplicate
6. Generate summary
7. Produce final PRReviewResult
"""
from __future__ import annotations

import time

import structlog

from app.analysis.aggregator import aggregate_issues, compute_review_summary_counts
from app.analysis.bandit_runner import run_bandit
from app.analysis.semgrep_runner import run_semgrep
from app.config import get_settings
from app.github.models import PRReviewResult, ReviewSummary
from app.llm.engine import LLMEngine
from app.parser.chunk_extractor import build_review_chunks
from app.parser.diff_parser import ParsedDiff, parse_diff

logger = structlog.get_logger(__name__)
settings = get_settings()


class ReviewBuilder:
    """
    Builds a complete PRReviewResult from a raw GitHub PR diff.

    Example:
        builder = ReviewBuilder()
        result = builder.build(
            raw_diff=diff_text,
            pr_number=42,
            repo_full_name="owner/repo",
            commit_sha="abc123",
            pr_title="Add login endpoint",
            pr_body="Closes #10",
        )
    """

    def __init__(self) -> None:
        self._llm = LLMEngine()

    def build(
        self,
        raw_diff: str,
        pr_number: int,
        repo_full_name: str,
        commit_sha: str,
        pr_title: str,
        pr_body: str,
    ) -> PRReviewResult:
        """
        Run the full review pipeline and return a PRReviewResult.
        This is a synchronous method (runs in a Celery worker thread).
        """
        t_start = time.monotonic()

        logger.info(
            "review.build.start",
            pr=pr_number,
            repo=repo_full_name,
            sha=commit_sha[:7],
        )

        # ── Step 1: Parse diff ──────────────────────────────────────────────
        parsed_diff = parse_diff(raw_diff)

        if not parsed_diff.files:
            logger.warning("review.build.empty_diff", pr=pr_number)
            return self._empty_result(pr_number, repo_full_name, commit_sha)

        # ── Step 2: Build review chunks ──────────────────────────────────────
        chunks = build_review_chunks(parsed_diff)
        logger.info("review.chunks.built", count=len(chunks))

        # ── Step 3: LLM review ───────────────────────────────────────────────
        llm_issues = self._llm.review_chunks(
            chunks=chunks,
            pr_title=pr_title,
            pr_body=pr_body,
        )
        logger.info("review.llm.done", issues=len(llm_issues))

        # ── Step 4: Static analysis ──────────────────────────────────────────
        python_files = [f for f in parsed_diff.files if f.language == "python"]
        bandit_issues = run_bandit(python_files)
        semgrep_issues = run_semgrep(parsed_diff.files)
        logger.info(
            "review.static.done",
            bandit=len(bandit_issues),
            semgrep=len(semgrep_issues),
        )

        # ── Step 5: Aggregate ─────────────────────────────────────────────────
        all_issues = aggregate_issues(
            llm_issues=llm_issues,
            bandit_issues=bandit_issues,
            semgrep_issues=semgrep_issues,
        )

        # ── Step 6: Auto-fix suggestions ─────────────────────────────────────
        if settings.AUTO_FIX_SUGGESTIONS:
            all_issues = self._enrich_with_fixes(all_issues, parsed_diff)

        # ── Step 7: Summarize ─────────────────────────────────────────────────
        summary_response = self._llm.summarize(
            pr_title=pr_title,
            issues=all_issues,
            file_count=len(parsed_diff.files),
            additions=parsed_diff.total_additions,
            deletions=parsed_diff.total_deletions,
        )

        counts = compute_review_summary_counts(all_issues)
        summary = ReviewSummary(
            **counts,
            overall_assessment=summary_response.overall_assessment,
            recommendation=summary_response.recommendation,
        )

        # Override has_blocking_issues from aggregator (more accurate)
        summary = summary.model_copy(
            update={"has_blocking_issues": counts["has_blocking_issues"]}
        )

        elapsed_ms = int((time.monotonic() - t_start) * 1000)

        logger.info(
            "review.build.done",
            pr=pr_number,
            issues=len(all_issues),
            recommendation=summary.recommendation,
            elapsed_ms=elapsed_ms,
            llm_input_tokens=self._llm.total_input_tokens,
            llm_output_tokens=self._llm.total_output_tokens,
        )

        return PRReviewResult(
            pr_number=pr_number,
            repo_full_name=repo_full_name,
            commit_sha=commit_sha,
            issues=all_issues,
            summary=summary,
            review_duration_ms=elapsed_ms,
            model_used=settings.LLM_MODEL,
            metadata={
                "files_reviewed": len(parsed_diff.files),
                "chunks_processed": len(chunks),
                "llm_input_tokens": self._llm.total_input_tokens,
                "llm_output_tokens": self._llm.total_output_tokens,
                "languages": list(parsed_diff.changed_languages),
            },
        )

    def _enrich_with_fixes(
        self, issues: list, parsed_diff: ParsedDiff
    ) -> list:
        """
        For high/critical issues without a fix suggestion, call LLM to generate one.
        Limits to 5 auto-fix calls to control cost.
        """
        from app.github.models import ReviewSeverity

        fix_candidates = [
            i for i in issues
            if i.severity in (ReviewSeverity.CRITICAL, ReviewSeverity.HIGH)
            and not i.fix_suggestion
            and i.code_snippet
        ][:5]

        lang_map = {f.display_path: f.language for f in parsed_diff.files}

        for issue in fix_candidates:
            lang = lang_map.get(issue.file_path, "unknown")
            fix = self._llm.generate_fix(issue, lang)
            if fix and fix.fixed_code:
                issue = issue.model_copy(
                    update={
                        "fix_suggestion": (
                            f"{fix.explanation}\n\n"
                            f"```{lang}\n{fix.fixed_code}\n```"
                        )
                    }
                )
                # Replace in list
                idx = issues.index(issue)
                issues[idx] = issue

        return issues

    def _empty_result(
        self, pr_number: int, repo_full_name: str, commit_sha: str
    ) -> PRReviewResult:
        """Return a clean result when there's nothing to review."""
        return PRReviewResult(
            pr_number=pr_number,
            repo_full_name=repo_full_name,
            commit_sha=commit_sha,
            issues=[],
            summary=ReviewSummary(
                total_issues=0,
                critical_count=0,
                high_count=0,
                medium_count=0,
                low_count=0,
                info_count=0,
                security_issues=0,
                bug_count=0,
                has_blocking_issues=False,
                overall_assessment="No reviewable changes found in this pull request.",
                recommendation="APPROVE",
            ),
            review_duration_ms=0,
            model_used=settings.LLM_MODEL,
        )