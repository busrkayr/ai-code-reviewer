"""
Celery application configuration.
"""
from __future__ import annotations

from celery import Celery

from app.config import get_settings

settings = get_settings()

celery_app = Celery(
    "code_reviewer",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.worker.tasks"],
)

celery_app.conf.update(
    # Serialization
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],

    # Reliability
    task_acks_late=True,            # Task tamamlandıktan sonra acknowledge et
    task_reject_on_worker_lost=True, # Worker ölürse task'ı geri koy
    worker_prefetch_multiplier=1,   # Her worker slot'u bir task alır

    # Timeout — LLM + static analysis zaman alabilir
    task_soft_time_limit=300,       # 5 dk: SoftTimeLimitExceeded fırlatır
    task_time_limit=360,            # 6 dk: hard kill

    # Result expiry
    result_expires=86400,           # 24 saat sonra sonuçları sil

    # Retry defaults
    task_default_retry_delay=30,
    task_max_retries=3,

    # Queue routing
    task_routes={
        "app.worker.tasks.run_pr_review": {"queue": "reviews"},
    },
    task_queues={
        "reviews": {
            "exchange": "reviews",
            "routing_key": "reviews",
        }
    },
    task_default_queue="reviews",

    # Timezone
    timezone="UTC",
    enable_utc=True,
)
