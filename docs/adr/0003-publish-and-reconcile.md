# 3. Mark, record intent, then reconcile

**Problem.** GitHub has no idempotency key for reviews. If the answer to "create review" is lost, we do
not know whether it exists.

**Decision.** Commit a `publications` row in state `sending` before the request, and put a hidden marker
with the run ID in the review. If an attempt finds that row, it first searches the PR's reviews for the
marker, written by our bot user, and adopts it. Findings go out as one review because GitHub creates it
completely or not at all.

**Consequences.** Crashes at any point are recovered in practice. This is still not exactly-once: GitHub
could accept a request and not list the review yet when we look. The retry delay makes that unlikely.
