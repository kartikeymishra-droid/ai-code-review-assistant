"""State changes for review runs.

pending -> running -> succeeded | failed | superseded
running -> pending   (retry, or recovery after a worker died)
failed  -> pending   (manual retry)

A worker owns a run through a lease token. Every change a worker makes checks the token
while holding the row lock, so a worker that lost its lease cannot overwrite newer state.
"""

import random
import uuid
from dataclasses import dataclass

from sqlalchemy import ColumnElement, exists, func, or_, select, update
from sqlalchemy.orm import Session

from reviewer.config import Settings
from reviewer.db import interval, transaction
from reviewer.jobs.outbox import enqueue_run
from reviewer.models import (
    AuditLog,
    Installation,
    LLMCall,
    OutboxMessage,
    Repository,
    ReviewRun,
    RunStatus,
)
from reviewer.observability import get_logger

log = get_logger(__name__)


class LeaseLost(Exception):
    """Someone else now decides what happens to this run."""


@dataclass(frozen=True)
class Lease:
    run_id: uuid.UUID
    token: uuid.UUID
    attempt: int


def _defer_if_installation_is_busy(session: Session, run_id: uuid.UUID, settings: Settings) -> bool:
    """Put a due run back for later, without using up an attempt."""
    limit = settings.max_parallel_runs_per_installation
    if not limit:
        return False
    # The lock makes workers count one after the other, so two cannot take the last place.
    installation_id = session.scalar(
        select(Installation.id)
        .join(Repository, Repository.installation_id == Installation.id)
        .join(ReviewRun, ReviewRun.repository_id == Repository.id)
        .where(ReviewRun.id == run_id)
        .with_for_update(of=Installation, key_share=True)
    )
    running = session.scalar(
        select(func.count())
        .select_from(ReviewRun)
        .join(Repository, Repository.id == ReviewRun.repository_id)
        .where(
            Repository.installation_id == installation_id,
            ReviewRun.status == RunStatus.RUNNING,
            ReviewRun.lease_expires_at > func.now(),  # a dead worker does not hold a place
        )
    )
    if (running or 0) < limit:
        return False
    run = session.scalar(select(ReviewRun).where(ReviewRun.id == run_id, *_due()).with_for_update())
    if run is not None:
        delay = settings.parallel_wait_seconds * random.uniform(0.5, 1)  # noqa: S311
        _requeue(session, run, delay, None, "Waiting for other reviews in this account")
        log.info("run_deferred", run_id=str(run_id), running=running)
    return True


def _due() -> tuple[ColumnElement[bool], ...]:
    return (
        ReviewRun.status == RunStatus.PENDING,
        or_(ReviewRun.next_attempt_at.is_(None), ReviewRun.next_attempt_at <= func.now()),
    )


def claim(run_id: uuid.UUID, settings: Settings) -> Lease | None:
    """Take the run if it is waiting. Duplicate jobs find it taken or finished and get None."""
    token = uuid.uuid4()
    with transaction() as session:
        if _defer_if_installation_is_busy(session, run_id, settings):
            return None
        attempt = session.scalar(
            update(ReviewRun)
            .where(ReviewRun.id == run_id, *_due())
            .values(
                status=RunStatus.RUNNING,
                lease_token=token,
                lease_expires_at=func.now() + interval(settings.lease_seconds),
                attempt=ReviewRun.attempt + 1,
                started_at=func.coalesce(ReviewRun.started_at, func.now()),
                next_attempt_at=None,
                error_code=None,
                status_reason=None,
            )
            .returning(ReviewRun.attempt)
        )
    return None if attempt is None else Lease(run_id, token, attempt)


def owned(session: Session, lease: Lease) -> ReviewRun:
    run = session.scalar(
        select(ReviewRun)
        .where(ReviewRun.id == lease.run_id, ReviewRun.lease_token == lease.token)
        .with_for_update()
    )
    if run is None:
        raise LeaseLost
    return run


def _finish(run: ReviewRun, status: RunStatus, code: str | None, reason: str | None) -> None:
    run.status = status
    run.error_code = code
    run.status_reason = reason
    run.lease_token = None
    run.lease_expires_at = None
    run.next_attempt_at = None
    run.finished_at = func.now()


def succeed(session: Session, run: ReviewRun) -> None:
    _finish(run, RunStatus.SUCCEEDED, None, None)


def supersede(lease: Lease, reason: str) -> None:
    with transaction() as session:
        _finish(owned(session, lease), RunStatus.SUPERSEDED, None, reason)


def fail(lease: Lease, code: str, reason: str) -> None:
    with transaction() as session:
        _finish(owned(session, lease), RunStatus.FAILED, code, reason)


def backoff_seconds(attempt: int, settings: Settings, retry_after: float | None = None) -> float:
    """Exponential with jitter over the upper half, never earlier than the server asked for."""
    ceiling = min(settings.retry_max_seconds, settings.retry_base_seconds * 2 ** (attempt - 1))
    delay = random.uniform(ceiling / 2, ceiling)  # noqa: S311 - spreads load, not a secret
    if retry_after is not None:
        delay = max(delay, retry_after + random.uniform(0, 5))  # noqa: S311
    return delay


def _requeue(session: Session, run: ReviewRun, delay: float, code: str | None, reason: str) -> None:
    run.status = RunStatus.PENDING
    run.lease_token = None
    run.lease_expires_at = None
    run.error_code = code
    run.status_reason = reason
    run.next_attempt_at = func.now() + interval(delay)
    enqueue_run(session, run.id, run.correlation_id, delay)


def retry_or_fail(
    lease: Lease, code: str, reason: str, settings: Settings, retry_after: float | None = None
) -> RunStatus:
    with transaction() as session:
        run = owned(session, lease)
        if lease.attempt >= settings.max_attempts:
            _finish(run, RunStatus.FAILED, code, f"{reason} (gave up after {lease.attempt} tries)")
            return RunStatus.FAILED
        _requeue(session, run, backoff_seconds(lease.attempt, settings, retry_after), code, reason)
        return RunStatus.PENDING


def recover(settings: Settings) -> dict[str, int]:
    """Put runs back in motion after a dead worker or a queue that lost messages."""
    counts = {"abandoned": 0, "lost": 0}
    with transaction() as session:
        abandoned = session.scalars(
            select(ReviewRun)
            .where(ReviewRun.status == RunStatus.RUNNING, ReviewRun.lease_expires_at < func.now())
            .limit(100)
            .with_for_update(skip_locked=True)
        ).all()
        for run in abandoned:
            counts["abandoned"] += 1
            reason = "The worker stopped before finishing"
            if run.attempt >= settings.max_attempts:
                _finish(run, RunStatus.FAILED, "abandoned", reason)
            else:
                _requeue(session, run, 0, "abandoned", reason)

        # Pending, nothing left in the outbox, and last handed to the queue long ago.
        recent_or_waiting = exists().where(
            OutboxMessage.run_id == ReviewRun.id,
            or_(
                OutboxMessage.published_at.is_(None),
                OutboxMessage.published_at > func.now() - interval(settings.lost_job_after_seconds),
            ),
        )
        lost = session.scalars(
            select(ReviewRun)
            .where(ReviewRun.status == RunStatus.PENDING, ~recent_or_waiting)
            .limit(100)
            .with_for_update(skip_locked=True)
        ).all()
        for run in lost:
            counts["lost"] += 1
            enqueue_run(session, run.id, run.correlation_id)
    if any(counts.values()):
        log.warning("runs_recovered", **counts)
    return counts


def retry_failed(session: Session, run: ReviewRun, actor: str, actor_id: uuid.UUID | None) -> bool:
    """Manual retry. Finished analysis is kept, so only the unfinished part runs again."""
    session.refresh(run, with_for_update=True)
    if run.status != RunStatus.FAILED:
        return False
    session.add(
        AuditLog(
            workspace_id=run.repository.workspace_id,
            actor_user_id=actor_id,
            actor=actor,
            action="run.retry",
            target_type="review_run",
            target_id=str(run.id),
            details={"previous_error": run.error_code},
        )
    )
    run.status = RunStatus.PENDING
    run.attempt = 0
    run.finished_at = None
    run.next_attempt_at = None
    run.error_code = None
    run.status_reason = None
    enqueue_run(session, run.id, run.correlation_id)
    return True


def budget_problem(session: Session, run: ReviewRun, settings: Settings) -> str | None:
    """Rolling per-repository limits. Parallel runs can overshoot by one run each."""
    since = func.now() - interval(86_400)
    runs = session.scalar(
        select(func.count())
        .select_from(ReviewRun)
        .where(
            ReviewRun.repository_id == run.repository_id,
            ReviewRun.started_at > since,
            ReviewRun.id != run.id,
        )
    )
    if (runs or 0) >= settings.max_runs_per_repo_per_day:
        return (
            f"The repository reached its limit of {settings.max_runs_per_repo_per_day} runs a day"
        )
    tokens = session.scalar(
        select(func.coalesce(func.sum(LLMCall.input_tokens + LLMCall.output_tokens), 0))
        .join(ReviewRun, ReviewRun.id == LLMCall.run_id)
        .where(ReviewRun.repository_id == run.repository_id, LLMCall.created_at > since)
    )
    if (tokens or 0) >= settings.max_tokens_per_repo_per_day:
        return (
            f"The repository reached its limit of {settings.max_tokens_per_repo_per_day:,} "
            "tokens a day"
        )
    return None
