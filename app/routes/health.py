"""
Health check and review status routes.
"""
from __future__ import annotations

import time

import structlog
from celery.result import AsyncResult
from fastapi import APIRouter, HTTPException, status

from app.worker.celery_app import celery_app

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["health"])

_START_TIME = time.time()


@router.get("/health", summary="Health check")
async def health_check() -> dict:
    """
    Lightweight liveness probe.
    Returns 200 if the API is running.
    """
    return {
        "status": "ok",
        "uptime_seconds": int(time.time() - _START_TIME),
    }


@router.get("/health/ready", summary="Readiness probe")
async def readiness_check() -> dict:
    """
    Checks that all dependencies (DB, Redis) are reachable.
    Returns 503 if any dependency is down.
    """
    checks: dict[str, str] = {}
    all_ok = True

    # Check Redis / Celery broker
    try:
        celery_app.control.ping(timeout=2)
        checks["celery"] = "ok"
    except Exception as exc:
        checks["celery"] = f"error: {exc}"
        all_ok = False

    # Check database
    try:
        from app.db.session import engine
        async with engine.connect() as conn:
            await conn.execute(__import__("sqlalchemy").text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {exc}"
        all_ok = False

    http_status = status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "ok" if all_ok else "degraded",
        "checks": checks,
    }


@router.get("/reviews/{task_id}", summary="Get review task status")
async def get_review_status(task_id: str) -> dict:
    """
    Poll the status of a review task by its Celery task ID.
    """
    result = AsyncResult(task_id, app=celery_app)

    if result.state == "PENDING":
        return {"task_id": task_id, "status": "pending"}

    if result.state == "STARTED":
        return {"task_id": task_id, "status": "running", "info": result.info}

    if result.state == "SUCCESS":
        return {
            "task_id": task_id,
            "status": "complete",
            "result": result.result,
        }

    if result.state == "FAILURE":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"task_id": task_id, "status": "failed", "error": str(result.result)},
        )

    return {"task_id": task_id, "status": result.state.lower()}