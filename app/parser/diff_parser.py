"""
Unified diff parser.

Parses GitHub PR diffs into structured objects that the LLM and static
analysis tools can consume. Built on top of the `unidiff` library.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Iterator

import structlog
import unidiff

from app.config import get_settings

logger = structlog.get_logger(__name__)
settings = get_settings()


@dataclass
class DiffLine:
    """A single line in a diff hunk."""
    line_type: str          # "added", "removed", "context"
    value: str              # raw line content (no leading +/- )
    source_line_no: int | None  # line number in OLD file
    target_line_no: int | None  # line number in NEW file


@dataclass
class DiffHunk:
    """A contiguous block of changes within a file."""
    source_start: int
    source_length: int
    target_start: int
    target_length: int
    lines: list[DiffLine] = field(default_factory=list)

    @property
    def added_lines(self) -> list[DiffLine]:
        return [l for l in self.lines if l.line_type == "added"]

    @property
    def removed_lines(self) -> list[DiffLine]:
        return [l for l in self.lines if l.line_type == "removed"]

    @property
    def changed_line_numbers(self) -> list[int]:
        """Target-side line numbers that were added or modified."""
        return [
            l.target_line_no
            for l in self.lines
            if l.line_type == "added" and l.target_line_no is not None
        ]


@dataclass
class ParsedFile:
    """A single file's worth of diff data."""
    source_path: str        # path before change (could be /dev/null for new files)
    target_path: str        # path after change (could be /dev/null for deletions)
    is_new_file: bool
    is_deleted_file: bool
    is_renamed: bool
    language: str           # inferred from file extension
    hunks: list[DiffHunk] = field(default_factory=list)

    # Full raw diff text for this file (sent to LLM)
    raw_patch: str = ""

    @property
    def display_path(self) -> str:
        return self.target_path if not self.is_deleted_file else self.source_path

    @property
    def total_additions(self) -> int:
        return sum(len(h.added_lines) for h in self.hunks)

    @property
    def total_deletions(self) -> int:
        return sum(len(h.removed_lines) for h in self.hunks)

    @property
    def all_changed_line_numbers(self) -> list[int]:
        nums = []
        for h in self.hunks:
            nums.extend(h.changed_line_numbers)
        return nums


@dataclass
class ParsedDiff:
    """The complete parsed diff for a pull request."""
    files: list[ParsedFile] = field(default_factory=list)

    @property
    def total_additions(self) -> int:
        return sum(f.total_additions for f in self.files)

    @property
    def total_deletions(self) -> int:
        return sum(f.total_deletions for f in self.files)

    @property
    def changed_languages(self) -> set[str]:
        return {f.language for f in self.files if f.language != "unknown"}

    def files_by_language(self, lang: str) -> list[ParsedFile]:
        return [f for f in self.files if f.language == lang]


# ─── Language detection ───────────────────────────────────────────────────────

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".c": "c",
    ".h": "c",
    ".swift": "swift",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".tf": "terraform",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".toml": "toml",
    ".sql": "sql",
    ".dockerfile": "dockerfile",
}


def _detect_language(path: str) -> str:
    """Infer programming language from file extension."""
    import pathlib
    suffix = pathlib.Path(path).suffix.lower()
    if not suffix and pathlib.Path(path).name.lower() in ("dockerfile", "makefile"):
        return pathlib.Path(path).name.lower()
    return _EXT_TO_LANG.get(suffix, "unknown")


# ─── Skip patterns ────────────────────────────────────────────────────────────

def _should_skip_file(path: str) -> bool:
    """Return True if the file should not be reviewed."""
    skip_patterns = [p.strip() for p in settings.SKIP_PATTERNS.split(",") if p.strip()]
    return any(fnmatch.fnmatch(path, pattern) for pattern in skip_patterns)


# ─── Main parser ──────────────────────────────────────────────────────────────

def parse_diff(raw_diff: str, max_files: int = 50) -> ParsedDiff:
    """
    Parse a unified diff string into a structured ParsedDiff.

    Args:
        raw_diff: The full unified diff text from GitHub.
        max_files: Maximum number of files to include (skips rest).

    Returns:
        ParsedDiff with all relevant files and hunks populated.
    """
    if not raw_diff.strip():
        logger.warning("diff_parser.empty_diff")
        return ParsedDiff()

    try:
        patch_set = unidiff.PatchSet(raw_diff)
    except Exception as exc:
        logger.error("diff_parser.parse_error", error=str(exc))
        return ParsedDiff()

    result = ParsedDiff()
    skipped_count = 0

    for patched_file in patch_set:
        source = patched_file.source_file.removeprefix("a/")
        target = patched_file.target_file.removeprefix("b/")
        display = target if target != "/dev/null" else source

        if _should_skip_file(display):
            logger.debug("diff_parser.file.skipped", path=display)
            skipped_count += 1
            continue

        if len(result.files) >= max_files:
            logger.warning("diff_parser.max_files_reached", limit=max_files)
            break

        parsed_file = ParsedFile(
            source_path=source,
            target_path=target,
            is_new_file=patched_file.is_added_file,
            is_deleted_file=patched_file.is_removed_file,
            is_renamed=patched_file.is_rename,
            language=_detect_language(display),
            raw_patch=_extract_raw_patch(raw_diff, display, source),
        )

        for hunk in patched_file:
            parsed_hunk = DiffHunk(
                source_start=hunk.source_start,
                source_length=hunk.source_length,
                target_start=hunk.target_start,
                target_length=hunk.target_length,
            )
            for line in hunk:
                parsed_hunk.lines.append(
                    DiffLine(
                        line_type=_map_line_type(line.line_type),
                        value=line.value.rstrip("\n"),
                        source_line_no=line.source_line_no,
                        target_line_no=line.target_line_no,
                    )
                )
            parsed_file.hunks.append(parsed_hunk)

        result.files.append(parsed_file)

    logger.info(
        "diff_parser.done",
        files_parsed=len(result.files),
        files_skipped=skipped_count,
        additions=result.total_additions,
        deletions=result.total_deletions,
    )
    return result


def _map_line_type(unidiff_type: str) -> str:
    mapping = {
        unidiff.LINE_TYPE_ADDED: "added",
        unidiff.LINE_TYPE_REMOVED: "removed",
        unidiff.LINE_TYPE_CONTEXT: "context",
    }
    return mapping.get(unidiff_type, "context")


def _extract_raw_patch(full_diff: str, target: str, source: str) -> str:
    """
    Extract the raw patch block for a specific file from the full diff text.
    Used to send per-file context to the LLM.
    """
    lines = full_diff.splitlines(keepends=True)
    result_lines: list[str] = []
    in_file = False

    for line in lines:
        if line.startswith("diff --git"):
            # Check if this diff block is for our file
            in_file = (
                f"b/{target}" in line or
                f"a/{source}" in line or
                target in line
            )
            if in_file:
                result_lines = [line]
            continue

        if in_file:
            if line.startswith("diff --git") and result_lines:
                break
            result_lines.append(line)

    return "".join(result_lines)


def iter_reviewable_chunks(
    parsed_diff: ParsedDiff,
    max_lines_per_chunk: int = 400,
) -> Iterator[tuple[ParsedFile, str]]:
    """
    Yield (file, chunk_text) tuples sized for LLM context windows.

    Large files are split into multiple chunks so we never exceed the
    model's context limit.
    """
    for parsed_file in parsed_diff.files:
        if parsed_file.is_deleted_file:
            # No point reviewing deleted files
            continue

        patch_lines = parsed_file.raw_patch.splitlines()
        if len(patch_lines) <= max_lines_per_chunk:
            yield parsed_file, parsed_file.raw_patch
        else:
            # Split into overlapping chunks (50-line overlap for context)
            overlap = 50
            step = max_lines_per_chunk - overlap
            for start in range(0, len(patch_lines), step):
                chunk = patch_lines[start : start + max_lines_per_chunk]
                yield parsed_file, "\n".join(chunk)