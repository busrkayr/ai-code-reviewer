"""
Webhook route.

Receives GitHub webhook events, validates signatures, and dispatches
review tasks to the Celery worker queue.
"""
from __future__ import annotations

import structlog
from fastapi import APIRouter, BackgroundTasks, Request, Response, status

from app.github.webhook import parse_pr_event
from app.worker.tasks import run_pr_review

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post(
    "/github",
    status_code=status.HTTP_202_ACCEPTED,
    summary="GitHub App webhook endpoint",
    description=(
        "Receives pull_request events from GitHub. "
        "Validates HMAC-SHA256 signature and dispatches review task."
    ),
)
async def github_webhook(request: Request, background_tasks: BackgroundTasks) -> dict:
    """
    Entry point for all GitHub App webhook events.

    We acknowledge immediately (202) and process asynchronously
    to avoid GitHub's 10-second webhook timeout.
    """
    payload = await parse_pr_event(request)

    if payload is None:
        # Non-actionable event (wrong type, draft, closed, etc.)
        return {"status": "ignored"}

    pr = payload.pull_request
    repo = payload.repository
    installation_id = payload.installation.id if payload.installation else None

    logger.info(
        "webhook.dispatching",
        pr=pr.number,
        repo=repo.full_name,
        action=payload.action,
        sha=pr.head.sha[:7],
    )

    # Dispatch to Celery
    task = run_pr_review.apply_async(
        kwargs={
            "installation_id": installation_id,
            "repo_full_name": repo.full_name,
            "pr_number": pr.number,
            "commit_sha": pr.head.sha,
            "pr_title": pr.title,
            "pr_body": pr.body or "",
        },
        # Deduplicate tasks for the same PR + commit (idempotency)
        task_id=f"review:{repo.full_name}:{pr.number}:{pr.head.sha[:12]}",
    )

    return {
        "status": "queued",
        "task_id": task.id,
        "pr": pr.number,
        "repo": repo.full_name,
    }