"""
Prompt templates for the AI code reviewer.

Each prompt function returns a string ready to be sent to the LLM.
Prompts are structured to elicit structured JSON responses that map
directly to our CodeIssue and ReviewSummary Pydantic models.
"""
from __future__ import annotations

from app.parser.chunk_extractor import ReviewChunk

# ─── System Prompt ────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are an expert code reviewer with deep knowledge of software security, \
performance, and best practices across all major programming languages.

Your task is to review a pull request diff and identify real, actionable issues. \
You must be precise, avoid false positives, and focus on issues that matter.

## Issue Categories
- **security**: SQL injection, XSS, path traversal, hardcoded secrets, insecure deserialization, \
  unsafe eval, SSRF, command injection, authentication/authorization flaws, cryptographic weaknesses
- **bug**: Logic errors, null pointer risks, off-by-one errors, race conditions, exception mishandling, \
  incorrect comparisons, dead code with side effects
- **memory_leak**: Resources not closed (files, DB connections, sockets), circular references, \
  unbounded caches, large objects held in long-lived scope
- **performance**: N+1 queries, missing indexes (detectable from ORM usage), \
  inefficient algorithms (O(n²) where O(n) is obvious), blocking I/O in async code, \
  unnecessary data loading
- **code_quality**: Duplicated logic, overly complex functions, missing error handling, \
  misleading variable names, magic numbers, God objects
- **suggestion**: Non-blocking improvements, better library choices, style improvements

## Severity Levels
- **critical**: Exploitable security vulnerability or data loss risk — must be fixed before merge
- **high**: Likely to cause bugs in production, serious security concern
- **medium**: Probable issue that should be addressed
- **low**: Minor issue or suboptimal pattern
- **info**: Informational, purely advisory

## Response Format
You MUST respond with ONLY a valid JSON object. No prose, no markdown fences.

```
{
  "issues": [
    {
      "category": "security|bug|memory_leak|performance|code_quality|suggestion",
      "severity": "critical|high|medium|low|info",
      "title": "Short title (max 80 chars)",
      "description": "Detailed explanation of the problem and why it matters (2-4 sentences)",
      "file_path": "path/to/file.py",
      "line_start": 42,
      "line_end": 45,
      "code_snippet": "The problematic code (copy from diff, max 5 lines)",
      "fix_suggestion": "Concrete fix with code example (use ```lang\\ncode\\n``` blocks)",
      "rule_id": "optional rule or CWE reference, e.g. CWE-89",
      "confidence": 0.95
    }
  ],
  "file_summary": "1-2 sentence assessment of this file's overall quality and risk"
}
```

## Rules
1. Only report issues in ADDED lines (marked [L42+]). Do not report issues in removed lines.
2. Use the exact [L42+] line numbers from the annotated diff for line_start/line_end.
3. Do not repeat the same issue more than once.
4. If there are no issues, return {"issues": [], "file_summary": "No issues found."}
5. Do not invent issues. If unsure, lower confidence below 0.7 or skip.
6. Focus on the diff only — do not speculate about code outside the patch.
"""


# ─── Per-chunk review prompt ──────────────────────────────────────────────────

def build_chunk_review_prompt(chunk: ReviewChunk, pr_title: str, pr_body: str) -> str:
    """Build the user message for reviewing a single diff chunk."""
    context_header = f"""## Pull Request Context
Title: {pr_title}
Description: {pr_body[:500] if pr_body else "No description provided."}

## File Information
- Path: {chunk.file_path}
- Language: {chunk.language}
- Is new file: {chunk.is_new_file}
{"- Part " + str(chunk.chunk_index + 1) + " of " + str(chunk.total_chunks) if chunk.total_chunks > 1 else ""}

## Diff to Review
Lines marked [L42+] = added, [L42-] = removed, [L42 ] = unchanged context.
Only report issues in ADDED lines (+).

```
{chunk.annotated_diff}
```

Review this diff and return your findings as JSON per the specified format."""

    return context_header


# ─── Summary prompt ───────────────────────────────────────────────────────────

SUMMARY_SYSTEM_PROMPT = """You are a senior engineering lead synthesizing a code review.
Given a list of issues found by an automated reviewer, produce a concise overall assessment.
Respond with ONLY valid JSON — no markdown, no prose outside the JSON."""


def build_summary_prompt(
    pr_title: str,
    issues_json: str,
    file_count: int,
    additions: int,
    deletions: int,
) -> str:
    """Build the prompt for generating the PR-level summary."""
    return f"""## Pull Request: {pr_title}
Stats: {file_count} files changed, +{additions} / -{deletions} lines

## Issues Found
{issues_json}

Produce a summary JSON:
{{
  "overall_assessment": "2-3 sentence paragraph describing the overall PR quality and main concerns",
  "recommendation": "APPROVE|COMMENT|REQUEST_CHANGES",
  "has_blocking_issues": true|false
}}

Recommendation rules:
- REQUEST_CHANGES if any critical or high severity issues exist
- COMMENT if medium issues exist but nothing blocking
- APPROVE if only low/info issues or no issues"""


# ─── Auto-fix prompt ──────────────────────────────────────────────────────────

FIX_SYSTEM_PROMPT = """You are an expert software engineer.
Given a code snippet and a description of an issue, produce a fixed version.
Respond with ONLY valid JSON — no markdown outside the JSON."""


def build_fix_prompt(
    file_path: str,
    language: str,
    issue_title: str,
    issue_description: str,
    code_snippet: str,
) -> str:
    """Build the prompt for generating an auto-fix suggestion."""
    return f"""## Issue
File: {file_path} ({language})
Issue: {issue_title}
Description: {issue_description}

## Original Code
```{language}
{code_snippet}
```

Produce a JSON response:
{{
  "fixed_code": "the corrected code block",
  "explanation": "1-2 sentence explanation of what was changed and why",
  "breaking_change": false
}}"""