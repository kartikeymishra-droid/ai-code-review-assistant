# 2. The database decides who owns a run

**Problem.** Jobs arrive twice, workers die, and a slow worker can wake up after being replaced.

**Decision.** A worker claims a run with one conditional `UPDATE` that sets a random lease token and an
expiry later than Celery's hard kill. Every later write locks the row and checks the token. The
dispatcher returns expired runs to `pending`, up to `MAX_ATTEMPTS`.

**Consequences.** Duplicate jobs are harmless, and a worker that lost its lease cannot overwrite newer
state. No heartbeat is needed, but recovery after a crash waits for the lease: 16 minutes by default.
Lower `JOB_HARD_TIME_LIMIT` to shorten it.
