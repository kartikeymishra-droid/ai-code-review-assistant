# 1. Hand work to the queue through a transactional outbox

**Problem.** Saving a run and publishing a job are two systems. A crash between them loses the review
or queues work that does not exist.

**Decision.** The webhook transaction also inserts an `outbox_messages` row. A dispatcher process
publishes due rows and marks them. Retries use the same table with a later `available_at`, instead of
Celery's countdown, which would keep waiting jobs in Redis.

**Consequences.** Redis can be down or wiped without losing work. Messages can be sent twice, so
claiming a run must be safe to repeat (ADR 2). It costs one more process and about a second of delay.

**Not chosen.** Publishing directly after commit (has the gap). Change data capture (too much to operate).
