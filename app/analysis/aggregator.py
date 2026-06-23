"""
Issue aggregator.

Merges findings from the LLM, Bandit, and Semgrep into a single
deduplicated, prioritized list of CodeIssue objects.
"""
from __future__ import annotations

from collections import defaultdict

import structlog

from app.config import get_settings
from app.github.models import CodeIssue, ReviewSeverity

logger = structlog.get_logger(__name__)
settings = get_settings()

# Severity ordering (higher = more severe)
_SEVERITY_RANK = {
    ReviewSeverity.CRITICAL: 5,
    ReviewSeverity.HIGH: 4,
    ReviewSeverity.MEDIUM: 3,
    ReviewSeverity.LOW: 2,
    ReviewSeverity.INFO: 1,
}

# Minimum severity to include in output
_SEVERITY_THRESHOLD_RANK = {
    "CRITICAL": 5,
    "HIGH": 4,
    "MEDIUM": 3,
    "LOW": 2,
    "INFO": 1,
}


def aggregate_issues(
    llm_issues: list[CodeIssue],
    bandit_issues: list[CodeIssue],
    semgrep_issues: list[CodeIssue],
) -> list[CodeIssue]:
    """
    Merge all issue sources into one deduplicated, sorted list.

    Deduplication strategy:
    - Static analysis tools and LLM can report the same issue.
    - We prefer static analysis tool reports (more precise line numbers)
      but keep LLM findings that have no static tool equivalent.
    - Issues within 3 lines of each other with the same file and similar
      category are considered duplicates; the highest-severity version wins.

    Args:
        llm_issues: Issues found by the LLM.
        bandit_issues: Issues found by Bandit (Python only).
        semgrep_issues: Issues found by Semgrep (multi-language).

    Returns:
        Sorted, deduplicated list of CodeIssue objects.
    """
    # Combine with source priority: static tools > LLM
    # (static tools are tagged for dedup preference)
    all_issues = [
        *semgrep_issues,   # highest priority — most precise
        *bandit_issues,
        *llm_issues,       # lowest priority in dedup, but widest coverage
    ]

    if not all_issues:
        return []

    # Apply severity threshold filter
    threshold_rank = _SEVERITY_THRESHOLD_RANK.get(
        settings.SECURITY_SEVERITY_THRESHOLD, 3
    )
    filtered = [
        i for i in all_issues
        if _SEVERITY_RANK.get(i.severity, 1) >= threshold_rank
    ]

    # Deduplicate
    deduped = _deduplicate_issues(filtered)

    # Sort: severity DESC, then file path, then line number
    sorted_issues = sorted(
        deduped,
        key=lambda i: (
            -_SEVERITY_RANK.get(i.severity, 1),
            i.file_path,
            i.line_start or 0,
        ),
    )

    stats = _compute_stats(sorted_issues, len(all_issues))
    logger.info(
        "aggregator.done",
        total_before_dedup=len(all_issues),
        total_after_dedup=len(sorted_issues),
        filtered_by_threshold=len(all_issues) - len(filtered),
        **stats,
    )

    return sorted_issues


def _deduplicate_issues(issues: list[CodeIssue]) -> list[CodeIssue]:
    """
    Remove near-duplicate issues.

    Two issues are duplicates if they share:
    - The same file path
    - Line numbers within 3 lines of each other
    - The same category

    The first occurrence (higher priority source) wins, unless the
    later one has higher severity — in that case we upgrade severity
    and keep the first's metadata.
    """
    # Group by file
    by_file: dict[str, list[CodeIssue]] = defaultdict(list)
    for issue in issues:
        by_file[issue.file_path].append(issue)

    unique: list[CodeIssue] = []

    for file_issues in by_file.values():
        seen: list[CodeIssue] = []

        for issue in file_issues:
            duplicate_idx = _find_duplicate(issue, seen)
            if duplicate_idx is None:
                seen.append(issue)
            else:
                # Keep the higher severity version
                existing = seen[duplicate_idx]
                if _SEVERITY_RANK.get(issue.severity, 1) > _SEVERITY_RANK.get(existing.severity, 1):
                    # Upgrade existing issue's severity
                    seen[duplicate_idx] = existing.model_copy(
                        update={"severity": issue.severity}
                    )

        unique.extend(seen)

    return unique


def _find_duplicate(issue: CodeIssue, existing: list[CodeIssue]) -> int | None:
    """Return index of a matching duplicate in `existing`, or None."""
    line = issue.line_start or 0

    for idx, other in enumerate(existing):
        if other.category != issue.category:
            continue
        other_line = other.line_start or 0
        if abs(line - other_line) <= 3:
            return idx

    return None


def _compute_stats(issues: list[CodeIssue], total_before: int) -> dict:
    counts: dict[str, int] = defaultdict(int)
    for issue in issues:
        counts[f"severity_{issue.severity}"] += 1
        counts[f"category_{issue.category}"] += 1
    return dict(counts)


def compute_review_summary_counts(issues: list[CodeIssue]) -> dict[str, int]:
    """Return per-severity and per-category counts for ReviewSummary."""
    return {
        "total_issues": len(issues),
        "critical_count": sum(1 for i in issues if i.severity == ReviewSeverity.CRITICAL),
        "high_count": sum(1 for i in issues if i.severity == ReviewSeverity.HIGH),
        "medium_count": sum(1 for i in issues if i.severity == ReviewSeverity.MEDIUM),
        "low_count": sum(1 for i in issues if i.severity == ReviewSeverity.LOW),
        "info_count": sum(1 for i in issues if i.severity == ReviewSeverity.INFO),
        "security_issues": sum(1 for i in issues if i.category.value == "security"),
        "bug_count": sum(1 for i in issues if i.category.value == "bug"),
        "has_blocking_issues": any(
            i.severity in (ReviewSeverity.CRITICAL, ReviewSeverity.HIGH)
            for i in issues
        ),
    }