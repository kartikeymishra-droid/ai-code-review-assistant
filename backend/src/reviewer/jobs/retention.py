"""Deletes old review data, including the source code quoted in findings.

A pull request's runs go together, once all of them finished before the cutoff. While a pull
request is active its old runs stay, because they stop known findings from being posted again.
Audit entries are kept; they hold no source code.
"""

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import aliased

from reviewer.config import Settings
from reviewer.db import interval, transaction
from reviewer.models import OutboxMessage, ReviewRun, WebhookEvent
from reviewer.observability import get_logger

log = get_logger(__name__)

BATCH = 200


def purge_once(settings: Settings) -> dict[str, int]:
    """Delete one batch. Safe to run in parallel; does nothing when retention is off."""
    if settings.retention_days == 0:
        return {"runs": 0, "events": 0}
    cutoff = func.now() - interval(settings.retention_days * 86_400)
    other = aliased(ReviewRun)
    still_needed = (
        select(other.id)
        .where(
            other.repository_id == ReviewRun.repository_id,
            other.pr_number == ReviewRun.pr_number,
            or_(other.finished_at.is_(None), other.finished_at >= cutoff),
        )
        .exists()
    )
    with transaction() as session:
        # The lock keeps a manual retry from reviving a run while it is being deleted.
        run_ids = session.scalars(
            select(ReviewRun.id)
            .where(ReviewRun.finished_at < cutoff, ~still_needed)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        ).all()
        if run_ids:
            session.execute(
                update(WebhookEvent).where(WebhookEvent.run_id.in_(run_ids)).values(run_id=None)
            )
            session.execute(delete(OutboxMessage).where(OutboxMessage.run_id.in_(run_ids)))
            # Findings, feedback, publications and model usage follow through foreign keys.
            session.execute(delete(ReviewRun).where(ReviewRun.id.in_(run_ids)))
        event_ids = session.scalars(
            select(WebhookEvent.id)
            .where(WebhookEvent.received_at < cutoff)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        ).all()
        if event_ids:
            session.execute(delete(WebhookEvent).where(WebhookEvent.id.in_(event_ids)))
    counts = {"runs": len(run_ids), "events": len(event_ids)}
    if any(counts.values()):
        log.info("old_data_deleted", **counts)
    return counts
