"""
Semgrep runner.

Runs Semgrep with security-focused rule sets across all supported languages
in the PR diff. Results are filtered to changed lines and converted to
CodeIssue objects.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import structlog

from app.github.models import CodeIssue, ReviewCategory, ReviewSeverity
from app.parser.diff_parser import ParsedFile

logger = structlog.get_logger(__name__)

# Semgrep rule sets to run (from the Semgrep registry)
SEMGREP_RULESETS = [
    "p/security-audit",
    "p/secrets",
    "p/owasp-top-ten",
    "p/sql-injection",
    "p/xss",
]

_SEVERITY_MAP = {
    "ERROR": ReviewSeverity.HIGH,
    "WARNING": ReviewSeverity.MEDIUM,
    "INFO": ReviewSeverity.LOW,
}


def run_semgrep(files: list[ParsedFile]) -> list[CodeIssue]:
    """
    Run Semgrep on all non-deleted files in the diff.

    Args:
        files: All ParsedFile objects from the diff (any language).

    Returns:
        List of CodeIssue objects from Semgrep findings.
    """
    non_deleted = [f for f in files if not f.is_deleted_file]
    if not non_deleted:
        return []

    issues: list[CodeIssue] = []

    with tempfile.TemporaryDirectory(prefix="semgrep_") as tmpdir:
        tmp_path = Path(tmpdir)
        file_line_map: dict[str, tuple[str, set[int]]] = {}

        for pf in non_deleted:
            content = _reconstruct_new_content(pf)
            if not content.strip():
                continue

            dest = tmp_path / pf.display_path.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

            file_line_map[str(dest)] = (
                pf.display_path,
                set(pf.all_changed_line_numbers),
            )

        if not file_line_map:
            return []

        try:
            issues = _run_semgrep_process(tmp_path, file_line_map)
        except Exception as exc:
            logger.error("semgrep.run.error", error=str(exc))

    logger.info("semgrep.done", issues_found=len(issues))
    return issues


def _run_semgrep_process(
    scan_dir: Path,
    file_line_map: dict[str, tuple[str, set[int]]],
) -> list[CodeIssue]:
    """Execute the semgrep binary and parse its JSON output."""
    cmd = [
        "semgrep",
        "scan",
        "--json",
        "--quiet",
        "--no-git-ignore",
        "--timeout", "30",
    ]

    # Add rulesets
    for ruleset in SEMGREP_RULESETS:
        cmd += ["--config", ruleset]

    cmd.append(str(scan_dir))

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
    )

    # Semgrep exit code 1 means findings, 0 means clean, 2+ means error
    if result.returncode >= 2:
        stderr_preview = result.stderr[:300] if result.stderr else "no stderr"
        logger.warning("semgrep.exit_error", code=result.returncode, stderr=stderr_preview)
        return []

    if not result.stdout.strip():
        return []

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("semgrep.json_parse.failed", raw=result.stdout[:200])
        return []

    return _parse_semgrep_results(data, file_line_map)


def _parse_semgrep_results(
    data: dict,
    file_line_map: dict[str, tuple[str, set[int]]],
) -> list[CodeIssue]:
    """Convert Semgrep JSON findings into CodeIssue objects."""
    issues: list[CodeIssue] = []

    for finding in data.get("results", []):
        tmp_file: str = finding.get("path", "")
        check_id: str = finding.get("check_id", "")
        message: str = finding.get("extra", {}).get("message", "")
        severity_str: str = finding.get("extra", {}).get("severity", "WARNING").upper()
        metadata: dict = finding.get("extra", {}).get("metadata", {})

        start_line: int = finding.get("start", {}).get("line", 0)
        end_line: int = finding.get("end", {}).get("line", start_line)
        snippet: str = finding.get("extra", {}).get("lines", "").strip()

        # Resolve original path
        orig_path: str | None = None
        changed_lines: set[int] = set()

        for tmp_path, (orig, lines) in file_line_map.items():
            if tmp_file == tmp_path or tmp_file.startswith(tmp_path):
                orig_path = orig
                changed_lines = lines
                break

        if not orig_path:
            continue

        # Filter: only report on changed lines (with buffer)
        buffer = 5
        if changed_lines and not any(
            abs(start_line - cl) <= buffer for cl in changed_lines
        ):
            continue

        severity = _SEVERITY_MAP.get(severity_str, ReviewSeverity.MEDIUM)

        # Determine category from rule metadata
        category = _infer_category(check_id, metadata)

        # Build fix suggestion from metadata
        fix_suggestion = _build_fix_suggestion(metadata, check_id)

        # Short human-readable title from check_id
        title = _humanize_rule_id(check_id)

        issues.append(CodeIssue(
            category=category,
            severity=severity,
            title=title,
            description=message,
            file_path=orig_path,
            line_start=start_line,
            line_end=end_line,
            code_snippet=snippet[:400] if snippet else None,
            fix_suggestion=fix_suggestion,
            rule_id=check_id,
            confidence=0.85,
        ))

    return issues


def _infer_category(check_id: str, metadata: dict) -> ReviewCategory:
    """Determine the category of a Semgrep finding from rule ID and metadata."""
    cwe_tags = metadata.get("cwe", [])
    if isinstance(cwe_tags, str):
        cwe_tags = [cwe_tags]

    lower_id = check_id.lower()

    if "secret" in lower_id or "credential" in lower_id or "api_key" in lower_id:
        return ReviewCategory.SECURITY
    if "injection" in lower_id or "xss" in lower_id or "sqli" in lower_id:
        return ReviewCategory.SECURITY
    if any("CWE-" in tag for tag in cwe_tags):
        return ReviewCategory.SECURITY
    if "memory" in lower_id or "leak" in lower_id:
        return ReviewCategory.MEMORY_LEAK
    if "perf" in lower_id or "slow" in lower_id:
        return ReviewCategory.PERFORMANCE

    return ReviewCategory.SECURITY  # Default for semgrep findings


def _build_fix_suggestion(metadata: dict, check_id: str) -> str | None:
    """Build a human-readable fix suggestion from Semgrep metadata."""
    parts: list[str] = []

    fix = metadata.get("fix", "")
    if fix:
        parts.append(f"**Suggested fix:** {fix}")

    refs = metadata.get("references", [])
    if refs:
        ref_links = " | ".join(f"[ref]({r})" for r in refs[:3])
        parts.append(f"**References:** {ref_links}")

    cwe = metadata.get("cwe", [])
    if cwe:
        cwe_str = ", ".join(cwe) if isinstance(cwe, list) else cwe
        parts.append(f"**CWE:** {cwe_str}")

    return "\n".join(parts) if parts else None


def _humanize_rule_id(check_id: str) -> str:
    """Convert a semgrep rule ID like 'python.django.security.injection.tainted-sql-string'
    into 'Tainted Sql String (Django Security)'."""
    parts = check_id.split(".")
    if len(parts) >= 2:
        # Last part is the specific rule name
        rule_name = parts[-1].replace("-", " ").replace("_", " ").title()
        # Try to include namespace context
        namespace = parts[1].title() if len(parts) > 2 else ""
        if namespace:
            return f"{rule_name} ({namespace})"
        return rule_name
    return check_id.replace("-", " ").replace("_", " ").title()


def _reconstruct_new_content(pf: ParsedFile) -> str:
    """
    Reconstruct the post-patch file content from hunk data.
    Context + added lines give us a mostly-valid file for static analysis.
    """
    lines: list[str] = []
    current = 1

    for hunk in pf.hunks:
        while current < hunk.target_start:
            lines.append("")
            current += 1
        for dl in hunk.lines:
            if dl.line_type in ("added", "context"):
                lines.append(dl.value)
                current += 1

    return "\n".join(lines)