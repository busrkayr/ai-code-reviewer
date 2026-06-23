"""
Review formatter.

Converts PRReviewResult into GitHub-flavored Markdown for:
- The main PR review body (collapsible summary + issue table)
- Inline review comments on specific lines
"""
from __future__ import annotations

from app.github.models import CodeIssue, PRReviewResult, ReviewSeverity


def format_review_body(result: PRReviewResult) -> str:
    """
    Build the main PR review body as GitHub Markdown.

    Structure:
    - Header with emoji verdict
    - Stats bar
    - Collapsible issue table by severity
    - Review metadata footer
    """
    s = result.summary
    lines: list[str] = []

    # ── Header ────────────────────────────────────────────────────────────────
    verdict_emoji = {
        "REQUEST_CHANGES": "🔴",
        "COMMENT": "🟡",
        "APPROVE": "🟢",
    }.get(s.recommendation, "🟡")

    verdict_text = {
        "REQUEST_CHANGES": "Changes Requested",
        "COMMENT": "Review Complete",
        "APPROVE": "Approved",
    }.get(s.recommendation, "Review Complete")

    lines.append(f"## {verdict_emoji} AI Code Review — {verdict_text}")
    lines.append("")

    # ── Summary paragraph ─────────────────────────────────────────────────────
    lines.append(s.overall_assessment)
    lines.append("")

    # ── Stats bar ─────────────────────────────────────────────────────────────
    if s.total_issues > 0:
        stat_parts = []
        if s.critical_count:
            stat_parts.append(f"🔴 **{s.critical_count}** Critical")
        if s.high_count:
            stat_parts.append(f"🟠 **{s.high_count}** High")
        if s.medium_count:
            stat_parts.append(f"🟡 **{s.medium_count}** Medium")
        if s.low_count:
            stat_parts.append(f"🔵 **{s.low_count}** Low")
        if s.info_count:
            stat_parts.append(f"⚪ **{s.info_count}** Info")

        lines.append(" &nbsp;|&nbsp; ".join(stat_parts))
        lines.append("")

    # ── Issue table ───────────────────────────────────────────────────────────
    if result.issues:
        blocking = [i for i in result.issues if i.severity in (ReviewSeverity.CRITICAL, ReviewSeverity.HIGH)]
        non_blocking = [i for i in result.issues if i.severity not in (ReviewSeverity.CRITICAL, ReviewSeverity.HIGH)]

        if blocking:
            lines.append("### 🚫 Blocking Issues")
            lines.append("")
            lines.extend(_format_issue_table(blocking))
            lines.append("")

        if non_blocking:
            summary_label = f"📋 {len(non_blocking)} additional finding{'s' if len(non_blocking) > 1 else ''}"
            lines.append(f"<details><summary>{summary_label}</summary>")
            lines.append("")
            lines.extend(_format_issue_table(non_blocking))
            lines.append("")
            lines.append("</details>")
            lines.append("")
    else:
        lines.append("✅ **No issues found.** Great work!")
        lines.append("")

    # ── Footer ────────────────────────────────────────────────────────────────
    meta = result.metadata
    lang_str = ", ".join(sorted(meta.get("languages", []))) or "—"
    lines.append("---")
    lines.append(
        f"<sub>🤖 Reviewed by AI Code Reviewer &nbsp;|&nbsp; "
        f"Model: `{result.model_used}` &nbsp;|&nbsp; "
        f"Files: {meta.get('files_reviewed', '?')} &nbsp;|&nbsp; "
        f"Languages: {lang_str} &nbsp;|&nbsp; "
        f"Duration: {result.review_duration_ms / 1000:.1f}s</sub>"
    )

    return "\n".join(lines)


def _format_issue_table(issues: list[CodeIssue]) -> list[str]:
    """Render a Markdown table of issues."""
    rows: list[str] = []
    rows.append("| Severity | Category | Location | Issue |")
    rows.append("|----------|----------|----------|-------|")

    for issue in issues:
        location = issue.file_path
        if issue.line_start:
            location += f":{issue.line_start}"
            if issue.line_end and issue.line_end != issue.line_start:
                location += f"–{issue.line_end}"

        category_label = f"{issue.category_emoji} {issue.category.value.replace('_', ' ').title()}"
        severity_label = issue.github_severity_label

        rows.append(
            f"| {severity_label} | {category_label} | `{location}` | {issue.title} |"
        )

    return rows


def build_inline_comments(issues: list[CodeIssue]) -> list[dict]:
    """
    Build GitHub inline review comment payloads.

    Only issues with a file_path and line_start can be inline comments.
    Issues without line information are included in the review body instead.

    Returns:
        List of dicts suitable for the GitHub Reviews API `comments` field.
    """
    comments: list[dict] = []

    for issue in issues:
        if not issue.line_start or not issue.file_path:
            continue

        body = _format_inline_comment(issue)

        comment: dict = {
            "path": issue.file_path,
            "body": body,
        }

        # GitHub requires `line` for single-line or `start_line`+`line` for multi-line
        if issue.line_end and issue.line_end != issue.line_start:
            comment["start_line"] = issue.line_start
            comment["line"] = issue.line_end
        else:
            comment["line"] = issue.line_start

        # Side is always RIGHT (the new file)
        comment["side"] = "RIGHT"

        comments.append(comment)

    return comments


def _format_inline_comment(issue: CodeIssue) -> str:
    """Format a single issue as an inline GitHub PR comment."""
    lines: list[str] = []

    # Header
    lines.append(
        f"{issue.github_severity_label} &nbsp; "
        f"{issue.category_emoji} **{issue.category.value.replace('_', ' ').title()}**"
        f" — {issue.title}"
    )
    lines.append("")

    # Description
    lines.append(issue.description)
    lines.append("")

    # Code snippet (if not already shown from context)
    if issue.code_snippet:
        lines.append("<details><summary>Affected code</summary>")
        lines.append("")
        lines.append(f"```\n{issue.code_snippet}\n```")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    # Fix suggestion
    if issue.fix_suggestion:
        lines.append("**💡 Suggested fix:**")
        lines.append("")
        lines.append(issue.fix_suggestion)
        lines.append("")

    # Rule reference
    if issue.rule_id:
        lines.append(f"<sub>Rule: `{issue.rule_id}` &nbsp;|&nbsp; Confidence: {issue.confidence:.0%}</sub>")

    return "\n".join(lines)