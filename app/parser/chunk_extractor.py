"""
Chunk extractor.

Prepares structured, annotated code chunks for LLM consumption.
Each chunk contains the file path, language, and the diff with line numbers
so the LLM can reference exact locations in its findings.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.parser.diff_parser import ParsedDiff, ParsedFile


@dataclass
class ReviewChunk:
    """A single unit of code to be reviewed by the LLM."""
    file_path: str
    language: str
    is_new_file: bool
    is_renamed: bool
    chunk_index: int        # 0-based, for large files split into parts
    total_chunks: int       # total parts for this file
    annotated_diff: str     # diff with line numbers added as comments
    changed_lines: list[int]  # target-side line numbers that were added
    raw_patch: str          # original patch without annotation


def build_review_chunks(
    parsed_diff: ParsedDiff,
    max_chunk_lines: int = 350,
) -> list[ReviewChunk]:
    """
    Convert a ParsedDiff into a list of ReviewChunks ready for LLM review.

    Each chunk is annotated with explicit line numbers so the LLM can
    reference exact positions when reporting issues.
    """
    chunks: list[ReviewChunk] = []

    for parsed_file in parsed_diff.files:
        if parsed_file.is_deleted_file:
            continue

        annotated = _annotate_diff(parsed_file)
        diff_lines = annotated.splitlines()
        changed_lines = parsed_file.all_changed_line_numbers

        if len(diff_lines) <= max_chunk_lines:
            chunks.append(ReviewChunk(
                file_path=parsed_file.display_path,
                language=parsed_file.language,
                is_new_file=parsed_file.is_new_file,
                is_renamed=parsed_file.is_renamed,
                chunk_index=0,
                total_chunks=1,
                annotated_diff=annotated,
                changed_lines=changed_lines,
                raw_patch=parsed_file.raw_patch,
            ))
        else:
            # Split large files, keep hunks together when possible
            parts = _split_into_parts(diff_lines, max_chunk_lines)
            total = len(parts)
            for idx, part_lines in enumerate(parts):
                chunks.append(ReviewChunk(
                    file_path=parsed_file.display_path,
                    language=parsed_file.language,
                    is_new_file=parsed_file.is_new_file,
                    is_renamed=parsed_file.is_renamed,
                    chunk_index=idx,
                    total_chunks=total,
                    annotated_diff="\n".join(part_lines),
                    changed_lines=changed_lines,
                    raw_patch=parsed_file.raw_patch,
                ))

    return chunks


def _annotate_diff(parsed_file: ParsedFile) -> str:
    """
    Add explicit line numbers to diff output.

    Transforms:
        +    user_input = request.args.get("q")

    Into:
        [L42+]    user_input = request.args.get("q")

    Legend:
        [L42+]  = line 42 in NEW file, was added
        [L41-]  = line 41 in OLD file, was removed
        [L40 ]  = line 40 (context, unchanged)
    """
    output_lines: list[str] = []
    output_lines.append(f"### File: {parsed_file.display_path}")
    output_lines.append(f"### Language: {parsed_file.language}")
    if parsed_file.is_new_file:
        output_lines.append("### Status: NEW FILE")
    elif parsed_file.is_renamed:
        output_lines.append(
            f"### Status: RENAMED from {parsed_file.source_path}"
        )
    output_lines.append("")

    for hunk in parsed_file.hunks:
        output_lines.append(
            f"@@ -{hunk.source_start},{hunk.source_length} "
            f"+{hunk.target_start},{hunk.target_length} @@"
        )
        for line in hunk.lines:
            if line.line_type == "added":
                lineno = line.target_line_no or 0
                marker = f"[L{lineno}+]"
            elif line.line_type == "removed":
                lineno = line.source_line_no or 0
                marker = f"[L{lineno}-]"
            else:
                lineno = line.target_line_no or line.source_line_no or 0
                marker = f"[L{lineno} ]"

            output_lines.append(f"{marker:10s} {line.value}")
        output_lines.append("")

    return "\n".join(output_lines)


def _split_into_parts(lines: list[str], max_size: int) -> list[list[str]]:
    """
    Split lines into parts of at most `max_size`, preferring to split at
    hunk boundaries (@@ lines) to keep context intact.
    """
    parts: list[list[str]] = []
    current: list[str] = []

    for line in lines:
        # Hunk boundary — good split point
        if line.startswith("@@") and len(current) >= max_size // 2:
            parts.append(current)
            current = []
        current.append(line)
        if len(current) >= max_size:
            parts.append(current)
            current = []

    if current:
        parts.append(current)

    return parts or [[]]


def chunk_summary(chunks: list[ReviewChunk]) -> str:
    """Human-readable summary of chunks for logging."""
    by_file: dict[str, int] = {}
    for c in chunks:
        by_file[c.file_path] = by_file.get(c.file_path, 0) + 1

    lines = [f"Total chunks: {len(chunks)}, files: {len(by_file)}"]
    for path, count in by_file.items():
        suffix = f" ({count} parts)" if count > 1 else ""
        lines.append(f"  {path}{suffix}")
    return "\n".join(lines)