"""
Bandit runner.

Runs the Bandit security linter on Python files extracted from the PR diff.
Results are converted to CodeIssue objects and merged with LLM findings.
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

# Map Bandit severity → our ReviewSeverity
_SEVERITY_MAP = {
    "HIGH": ReviewSeverity.HIGH,
    "MEDIUM": ReviewSeverity.MEDIUM,
    "LOW": ReviewSeverity.LOW,
}

# Map Bandit confidence → float
_CONFIDENCE_MAP = {
    "HIGH": 0.95,
    "MEDIUM": 0.75,
    "LOW": 0.50,
}


def run_bandit(python_files: list[ParsedFile]) -> list[CodeIssue]:
    """
    Run Bandit on the added/changed lines of Python files.

    We write each file's patch content into a temp directory and run
    Bandit across it, then filter results to only changed line numbers.

    Args:
        python_files: ParsedFile objects with language == "python".

    Returns:
        List of CodeIssue objects from Bandit findings.
    """
    if not python_files:
        return []

    issues: list[CodeIssue] = []

    with tempfile.TemporaryDirectory(prefix="bandit_") as tmpdir:
        tmp_path = Path(tmpdir)

        # Write the added content of each file to disk
        file_line_map: dict[str, tuple[str, set[int]]] = {}

        for pf in python_files:
            if pf.is_deleted_file:
                continue

            added_lines_content = _extract_added_content(pf)
            if not added_lines_content.strip():
                continue

            # Preserve relative path structure
            dest = tmp_path / pf.display_path.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(added_lines_content, encoding="utf-8")

            changed_set = set(pf.all_changed_line_numbers)
            file_line_map[str(dest)] = (pf.display_path, changed_set)

        if not file_line_map:
            return []

        # Run Bandit
        try:
            result = subprocess.run(
                [
                    "bandit",
                    "-r",             # recursive
                    "-f", "json",     # JSON output
                    "-l",             # include low severity
                    "-i",             # include low confidence
                    str(tmp_path),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )

            if result.returncode not in (0, 1):
                # 0 = no issues, 1 = issues found, 2+ = error
                logger.error(
                    "bandit.run.error",
                    returncode=result.returncode,
                    stderr=result.stderr[:500],
                )
                return []

            data = json.loads(result.stdout)
            issues = _parse_bandit_output(data, file_line_map)

        except subprocess.TimeoutExpired:
            logger.error("bandit.run.timeout")
        except FileNotFoundError:
            logger.warning("bandit.not_installed")
        except json.JSONDecodeError as exc:
            logger.error("bandit.json_parse.error", error=str(exc))

    logger.info("bandit.done", issues_found=len(issues))
    return issues


def _extract_added_content(pf: ParsedFile) -> str:
    """
    Reconstruct the new file content from added + context lines.
    We include context lines so Bandit has syntactically valid code to parse.
    """
    lines: list[str] = []
    current_line = 1

    for hunk in pf.hunks:
        # Fill gaps between hunks with empty lines
        while current_line < hunk.target_start:
            lines.append("")
            current_line += 1

        for diff_line in hunk.lines:
            if diff_line.line_type in ("added", "context"):
                lines.append(diff_line.value)
                current_line += 1

    return "\n".join(lines)


def _parse_bandit_output(
    data: dict,
    file_line_map: dict[str, tuple[str, set[int]]],
) -> list[CodeIssue]:
    """Convert Bandit JSON results into CodeIssue objects."""
    issues: list[CodeIssue] = []

    for result in data.get("results", []):
        tmp_file = result.get("filename", "")
        issue_line: int = result.get("line_number", 0)
        test_id: str = result.get("test_id", "")
        test_name: str = result.get("test_name", "")
        issue_text: str = result.get("issue_text", "")
        severity_str: str = result.get("issue_severity", "LOW").upper()
        confidence_str: str = result.get("issue_confidence", "MEDIUM").upper()
        code: str = result.get("code", "").strip()
        more_info: str = result.get("more_info", "")

        # Find which original file this maps to
        orig_path: str | None = None
        changed_lines: set[int] = set()

        for tmp_path, (orig, lines) in file_line_map.items():
            if tmp_file.startswith(tmp_path) or tmp_path in tmp_file:
                orig_path = orig
                changed_lines = lines
                break

        if orig_path is None:
            continue

        # Only report issues on changed lines (with a small buffer)
        buffer = 3
        if changed_lines and not any(
            abs(issue_line - cl) <= buffer for cl in changed_lines
        ):
            continue

        severity = _SEVERITY_MAP.get(severity_str, ReviewSeverity.LOW)
        confidence = _CONFIDENCE_MAP.get(confidence_str, 0.6)

        fix_suggestion = None
        if more_info:
            fix_suggestion = f"See: {more_info}"

        issues.append(CodeIssue(
            category=ReviewCategory.SECURITY,
            severity=severity,
            title=f"[Bandit {test_id}] {test_name.replace('_', ' ').title()}",
            description=issue_text,
            file_path=orig_path,
            line_start=issue_line,
            line_end=issue_line,
            code_snippet=code[:300] if code else None,
            fix_suggestion=fix_suggestion,
            rule_id=test_id,
            confidence=confidence,
        ))

    return issues