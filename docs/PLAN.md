# Implementation plan

The repository started empty. Build order:

1. **Vertical slice.** Signed fixture webhook -> `webhook_events` + `review_runs` + `outbox_messages`
   in one transaction -> dispatcher -> Celery worker -> mock analysis -> stored findings -> dashboard.
2. **Real integrations.** One GitHub adapter (`githubkit`, App auth) used everywhere. Local mode points it
   at a fake GitHub HTTP server instead of swapping in a second adapter. Anthropic provider behind `LLMProvider`.
3. **Reliability and authorization.** Leases with fencing tokens, retries through the outbox, abandoned-run
   recovery, publish reconciliation, workspace + repository grants on every query.
4. **Tests and evaluation.** Tests run on real PostgreSQL. Synthetic corpus with precision/recall.
5. **Verification.** Lint, types, tests, a Compose end-to-end run, and a worker-kill drill.

Decisions with trade-offs are recorded in [`docs/adr`](adr/).
