"""
Celery tasks.

run_pr_review görevi:
  1. GitHub'dan PR diff'ini çeker
  2. LLM + static analysis pipeline'ını çalıştırır
  3. Sonuçları PR'a yorum olarak gönderir
  4. Veritabanına kaydeder
"""
from __future__ import annotations

import asyncio

import structlog
from celery import Task
from celery.exceptions import SoftTimeLimitExceeded

from app.worker.celery_app import celery_app

logger = structlog.get_logger(__name__)


class BaseReviewTask(Task):
    """Ortak state tutmak için base task sınıfı."""
    abstract = True


@celery_app.task(
    base=BaseReviewTask,
    bind=True,
    name="app.worker.tasks.run_pr_review",
    max_retries=3,
    default_retry_delay=60,
    acks_late=True,
)
def run_pr_review(
    self: BaseReviewTask,
    installation_id: int | None,
    repo_full_name: str,
    pr_number: int,
    commit_sha: str,
    pr_title: str,
    pr_body: str,
) -> dict:
    """
    Ana review task'ı.

    Args:
        installation_id : GitHub App installation ID (auth için).
        repo_full_name  : "owner/repo" formatında.
        pr_number       : Pull request numarası.
        commit_sha      : PR'ın HEAD commit SHA'sı.
        pr_title        : LLM context'i için PR başlığı.
        pr_body         : LLM context'i için PR açıklaması.

    Returns:
        Issue sayıları ve öneri içeren özet dict.
    """
    log = logger.bind(
        pr=pr_number,
        repo=repo_full_name,
        sha=commit_sha[:7],
        task_id=self.request.id,
    )
    log.info("task.run_pr_review.start")

    owner, repo = repo_full_name.split("/", 1)

    try:
        # Celery worker thread'inde async kodu çalıştır
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(
                _async_review_pipeline(
                    installation_id=installation_id,
                    owner=owner,
                    repo=repo,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    commit_sha=commit_sha,
                    pr_title=pr_title,
                    pr_body=pr_body,
                    log=log,
                )
            )
        finally:
            loop.close()

        log.info(
            "task.run_pr_review.done",
            issues=result["total_issues"],
            recommendation=result["recommendation"],
            duration_ms=result["duration_ms"],
        )
        return result

    except SoftTimeLimitExceeded:
        log.error("task.run_pr_review.timeout")
        raise

    except Exception as exc:
        log.exception("task.run_pr_review.error", error=str(exc))
        # Üstel geri çekilme ile tekrar dene
        raise self.retry(exc=exc, countdown=60 * (2 ** self.request.retries))


# ─── Async pipeline ──────────────────────────────────────────────────────────

async def _async_review_pipeline(
    installation_id: int | None,
    owner: str,
    repo: str,
    repo_full_name: str,
    pr_number: int,
    commit_sha: str,
    pr_title: str,
    pr_body: str,
    log,
) -> dict:
    """
    GitHub I/O gerektiren async kısım.

    Adımlar:
      1. GitHub client oluştur
      2. Check run başlat (PR'da "In Progress" gösterir)
      3. Diff'i çek
      4. Review pipeline'ını çalıştır (thread pool'da)
      5. Sonuçları PR'a gönder
      6. Check run'ı güncelle
      7. Veritabanına kaydet
    """
    from app.db.session import save_review_result
    from app.github.client import GitHubClient
    from app.report.builder import ReviewBuilder

    # ── 1. GitHub client ──────────────────────────────────────────────────────
    if not installation_id:
        raise ValueError("installation_id zorunludur")

    gh = await GitHubClient.from_installation(installation_id)

    # ── 2. Check run başlat ───────────────────────────────────────────────────
    check_run_id: int | None = None
    try:
        pr_stub = {"head": {"sha": commit_sha}}
        check_run_id = await gh.create_check_run(owner, repo, pr_stub)
        log.debug("task.check_run.created", check_run_id=check_run_id)
    except Exception as exc:
        log.warning("task.check_run.create_failed", error=str(exc))

    # ── 3. Diff çek ───────────────────────────────────────────────────────────
    log.info("task.fetching_diff")
    raw_diff = await gh.get_pr_diff(owner, repo, pr_number)
    log.info("task.diff_fetched", size_bytes=len(raw_diff))

    # ── 4. Review pipeline (CPU-bound → thread pool) ──────────────────────────
    builder = ReviewBuilder()
    result = await asyncio.to_thread(
        builder.build,
        raw_diff=raw_diff,
        pr_number=pr_number,
        repo_full_name=repo_full_name,
        commit_sha=commit_sha,
        pr_title=pr_title,
        pr_body=pr_body,
    )

    # ── 5. PR'a review gönder ────────────────────────────────────────────────
    log.info("task.posting_review", issues=result.summary.total_issues)
    await gh.create_review(owner, repo, pr_number, result)

    # ── 6. Check run güncelle ────────────────────────────────────────────────
    if check_run_id:
        conclusion = "failure" if result.summary.has_blocking_issues else "success"
        try:
            await gh.update_check_run(
                owner=owner,
                repo=repo,
                check_run_id=check_run_id,
                conclusion=conclusion,
                title=f"AI Review — {result.summary.recommendation}",
                summary=result.summary.overall_assessment,
            )
        except Exception as exc:
            log.warning("task.check_run.update_failed", error=str(exc))

    # ── 7. DB'ye kaydet ──────────────────────────────────────────────────────
    try:
        await save_review_result(result)
    except Exception as exc:
        log.warning("task.db.save_failed", error=str(exc))

    return {
        "total_issues":   result.summary.total_issues,
        "critical":       result.summary.critical_count,
        "high":           result.summary.high_count,
        "medium":         result.summary.medium_count,
        "low":            result.summary.low_count,
        "recommendation": result.summary.recommendation,
        "duration_ms":    result.review_duration_ms,
    }
