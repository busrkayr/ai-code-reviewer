"""
GitHub App client.

Handles:
- JWT generation for App authentication
- Installation access token retrieval (cached)
- PR diff fetching
- PR comment / review posting
"""
from __future__ import annotations

import time
from functools import lru_cache
from typing import TYPE_CHECKING

import httpx
import jwt
import structlog

from app.config import get_settings

if TYPE_CHECKING:
    from app.github.models import CodeIssue, PRReviewResult

logger = structlog.get_logger(__name__)
settings = get_settings()

_TOKEN_CACHE: dict[int, tuple[str, float]] = {}  # installation_id → (token, expires_at)
_CACHE_BUFFER_SECONDS = 60  # refresh tokens 1 minute before expiry


def _generate_jwt() -> str:
    """Generate a GitHub App JWT (valid for 10 minutes)."""
    now = int(time.time())
    payload = {
        "iat": now - 60,   # issued-at (60s leeway)
        "exp": now + 600,  # 10 minutes
        "iss": str(settings.GITHUB_APP_ID),
    }
    private_key = settings.GITHUB_PRIVATE_KEY.replace("\\n", "\n")
    return jwt.encode(payload, private_key, algorithm="RS256")


async def get_installation_token(installation_id: int) -> str:
    """Return a cached or fresh installation access token."""
    now = time.time()
    cached = _TOKEN_CACHE.get(installation_id)
    if cached and cached[1] > now + _CACHE_BUFFER_SECONDS:
        return cached[0]

    app_jwt = _generate_jwt()
    url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {app_jwt}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        resp.raise_for_status()
        data = resp.json()

    token = data["token"]
    # expires_at is ISO-8601; parse rough epoch
    import datetime
    expires_dt = datetime.datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    expires_ts = expires_dt.timestamp()
    _TOKEN_CACHE[installation_id] = (token, expires_ts)

    logger.info("github.token.refreshed", installation_id=installation_id)
    return token


class GitHubClient:
    """Thin async wrapper around the GitHub REST API for a given installation."""

    BASE_URL = "https://api.github.com"

    def __init__(self, installation_id: int, token: str) -> None:
        self.installation_id = installation_id
        self._token = token
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @classmethod
    async def from_installation(cls, installation_id: int) -> "GitHubClient":
        token = await get_installation_token(installation_id)
        return cls(installation_id, token)

    async def get_pr_diff(self, owner: str, repo: str, pr_number: int) -> str:
        """Fetch the unified diff of a pull request."""
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/pulls/{pr_number}"
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                url,
                headers={**self._headers, "Accept": "application/vnd.github.v3.diff"},
            )
            resp.raise_for_status()
        return resp.text

    async def get_pr_files(self, owner: str, repo: str, pr_number: int) -> list[dict]:
        """Return list of changed files with patch info."""
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/pulls/{pr_number}/files"
        files: list[dict] = []
        page = 1

        async with httpx.AsyncClient(timeout=30) as client:
            while True:
                resp = await client.get(
                    url,
                    headers=self._headers,
                    params={"per_page": 100, "page": page},
                )
                resp.raise_for_status()
                batch = resp.json()
                if not batch:
                    break
                files.extend(batch)
                if len(batch) < 100:
                    break
                page += 1

        return files

    async def get_file_content(
        self, owner: str, repo: str, path: str, ref: str
    ) -> str | None:
        """Fetch raw file content at a specific git ref."""
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/contents/{path}"
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(
                    url,
                    headers=self._headers,
                    params={"ref": ref},
                )
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                import base64
                data = resp.json()
                if data.get("encoding") == "base64":
                    return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        except Exception as exc:
            logger.warning("github.file_content.error", path=path, error=str(exc))
        return None

    async def create_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        review_result: "PRReviewResult",
    ) -> None:
        """Post a full GitHub PR review with inline comments."""
        from app.report.formatter import format_review_body, build_inline_comments

        body = format_review_body(review_result)
        inline_comments = build_inline_comments(review_result.issues)

        event = "COMMENT"
        if review_result.summary.recommendation == "REQUEST_CHANGES":
            event = "REQUEST_CHANGES"
        elif review_result.summary.recommendation == "APPROVE":
            event = "APPROVE"

        payload: dict = {
            "commit_id": review_result.commit_sha,
            "body": body,
            "event": event,
            "comments": inline_comments,
        }

        url = f"{self.BASE_URL}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, headers=self._headers, json=payload)
            if resp.status_code == 422:
                # Inline comments may reference invalid positions — fall back to body-only
                logger.warning("github.review.inline_fallback", pr=pr_number)
                payload["comments"] = []
                resp = await client.post(url, headers=self._headers, json=payload)
            resp.raise_for_status()

        logger.info(
            "github.review.posted",
            pr=pr_number,
            event=event,
            issues=review_result.summary.total_issues,
        )

    async def post_comment(
        self, owner: str, repo: str, pr_number: int, body: str
    ) -> None:
        """Post a plain issue comment on the PR."""
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/issues/{pr_number}/comments"
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, headers=self._headers, json={"body": body})
            resp.raise_for_status()

    async def update_check_run(
        self,
        owner: str,
        repo: str,
        check_run_id: int,
        conclusion: str,
        title: str,
        summary: str,
    ) -> None:
        """Update a GitHub check run with review results."""
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/check-runs/{check_run_id}"
        payload = {
            "status": "completed",
            "conclusion": conclusion,  # success, failure, neutral
            "output": {"title": title, "summary": summary},
        }
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.patch(url, headers=self._headers, json=payload)
            resp.raise_for_status()

    async def create_check_run(
        self, owner: str, repo: str, pr: dict
    ) -> int:
        """Create a pending check run and return its ID."""
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/check-runs"
        payload = {
            "name": "AI Code Review",
            "head_sha": pr["head"]["sha"],
            "status": "in_progress",
            "started_at": __import__("datetime").datetime.utcnow().isoformat() + "Z",
            "output": {
                "title": "Reviewing your code...",
                "summary": "The AI reviewer is analyzing your pull request.",
            },
        }
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, headers=self._headers, json=payload)
            resp.raise_for_status()
        return resp.json()["id"]