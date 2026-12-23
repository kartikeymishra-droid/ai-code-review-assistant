"""Celery wiring. The database, not Celery, decides whether and when a run is retried."""

import uuid
from typing import Any

import structlog
from celery import Celery
from celery.signals import setup_logging, worker_process_init

from reviewer.config import get_settings
from reviewer.db import reset_engine
from reviewer.jobs.pipeline import Job
from reviewer.llm import build_provider
from reviewer.models import OutboxMessage
from reviewer.observability import configure_logging

settings = get_settings()

app = Celery("reviewer", broker=settings.redis_url)
app.conf.update(
    task_ignore_result=True,
    task_serializer="json",
    accept_content=["json"],
    # Acknowledge after the work. Redelivery is harmless because runs are claimed in the database.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_soft_time_limit=settings.job_soft_time_limit,
    task_time_limit=settings.job_hard_time_limit,
    worker_max_tasks_per_child=100,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        "visibility_timeout": settings.lease_seconds + 60,
        "socket_connect_timeout": 3,
        "socket_timeout": 5,
    },
    task_default_queue="reviews",
)


@setup_logging.connect  # type: ignore[untyped-decorator]
def _logging(**_: Any) -> None:
    configure_logging(settings.log_level)


@worker_process_init.connect  # type: ignore[untyped-decorator]
def _after_fork(**_: Any) -> None:
    reset_engine()


@app.task(name="reviewer.process_run")  # type: ignore[untyped-decorator]
def process_run(run_id: str, correlation_id: str) -> None:
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(correlation_id=correlation_id)
    Job(settings, build_provider(settings)).process(uuid.UUID(run_id))


def publish_to_queue(message: OutboxMessage) -> None:
    process_run.apply_async(
        args=[str(message.run_id), message.correlation_id], task_id=str(message.id), retry=False
    )
