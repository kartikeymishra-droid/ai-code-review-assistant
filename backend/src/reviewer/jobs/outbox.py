"""Transactional outbox: the only way work reaches the queue."""

import uuid
from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from reviewer.db import interval, transaction
from reviewer.models import OutboxMessage
from reviewer.observability import get_logger, redact_text

log = get_logger(__name__)

RUN_REQUESTED = "review.run_requested"
BATCH = 50

Publish = Callable[[OutboxMessage], None]


def enqueue_run(
    session: Session, run_id: uuid.UUID, correlation_id: str, delay_seconds: float = 0
) -> None:
    """Call inside the transaction that makes the run runnable."""
    session.add(
        OutboxMessage(
            topic=RUN_REQUESTED,
            run_id=run_id,
            correlation_id=correlation_id,
            available_at=func.now() + interval(delay_seconds),
        )
    )


def dispatch_once(publish: Publish) -> int:
    """Publish due messages. At-least-once: a crash before commit publishes them again."""
    sent = 0
    with transaction() as session:
        due = session.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.published_at.is_(None), OutboxMessage.available_at <= func.now())
            .order_by(OutboxMessage.available_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        ).all()
        for message in due:
            message.publish_attempts += 1
            try:
                publish(message)
            except Exception as exc:
                # The broker is probably down for all of them. Keep the rest for the next round.
                delay = min(60, 2 ** min(message.publish_attempts, 6))
                message.last_error = redact_text(f"{type(exc).__name__}: {exc}")[:500]
                message.available_at = func.now() + interval(delay)
                log.warning(
                    "outbox_publish_failed", run_id=str(message.run_id), error=type(exc).__name__
                )
                break
            message.published_at = func.now()
            message.last_error = None
            sent += 1
    return sent
