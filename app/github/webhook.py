"""
GitHub webhook handler.

Verifies HMAC-SHA256 signatures and routes events to the appropriate handlers.
"""
from __future__ import annotations

import hashlib
import hmac

import structlog
from fastapi import HTTPException, Request, status

from app.config import get_settings
from app.github.models import PRAction, PRWebhookPayload

logger = structlog.get_logger(__name__)
settings = get_settings()


def verify_webhook_signature(payload_bytes: bytes, signature_header: str | None) -> None:
    """
    Verify the GitHub webhook HMAC-SHA256 signature.

    Raises HTTP 401 if the signature is missing or invalid.
    """
    if not signature_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Hub-Signature-256 header",
        )

    if not signature_header.startswith("sha256="):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid signature format",
        )

    expected = hmac.new(
        settings.GITHUB_WEBHOOK_SECRET.encode(),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()

    received = signature_header.removeprefix("sha256=")

    if not hmac.compare_digest(expected, received):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook signature verification failed",
        )


async def parse_pr_event(request: Request) -> PRWebhookPayload | None:
    """
    Parse and validate a pull_request webhook event.

    Returns None for events that should be ignored (draft PRs, closed, etc.).
    """
    event_type = request.headers.get("X-GitHub-Event", "")
    if event_type != "pull_request":
        logger.debug("webhook.ignored", event=event_type)
        return None

    raw_body = await request.body()
    verify_webhook_signature(
        raw_body,
        request.headers.get("X-Hub-Signature-256"),
    )

    payload = PRWebhookPayload.model_validate_json(raw_body)
    action = payload.action
    pr = payload.pull_request

    # Skip non-review-triggering actions
    reviewable_actions = {
        PRAction.OPENED,
        PRAction.SYNCHRONIZE,
        PRAction.REOPENED,
        PRAction.READY_FOR_REVIEW,
    }
    if action not in reviewable_actions:
        logger.debug("webhook.action.skipped", action=action)
        return None

    # Skip draft PRs
    if pr.draft:
        logger.debug("webhook.draft.skipped", pr=pr.number)
        return None

    # Skip massive PRs (configurable)
    max_lines = settings.MAX_DIFF_LINES
    if pr.additions + pr.deletions > max_lines:
        logger.warning(
            "webhook.pr.too_large",
            pr=pr.number,
            additions=pr.additions,
            deletions=pr.deletions,
            limit=max_lines,
        )
        # Still process but we'll truncate the diff later
        # Return payload so caller can decide

    logger.info(
        "webhook.pr.accepted",
        action=action,
        pr=pr.number,
        repo=payload.repository.full_name,
        sha=pr.head.sha[:7],
    )
    return payload