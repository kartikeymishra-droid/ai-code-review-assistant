# Architecture

```mermaid
flowchart LR
  GH[GitHub]
  B[Browser]
  subgraph App
    WEB[Dashboard<br/>Next.js]
    API[API<br/>FastAPI]
    DB[(PostgreSQL)]
    DIS[Dispatcher]
    R[(Redis)]
    W[Workers<br/>Celery]
  end
  LLM[Model provider]

  B --> WEB -->|/api| API
  GH -->|signed webhook| API
  API -->|event + run + outbox message<br/>in one transaction| DB
  DIS -->|due messages, expired leases| DB
  DIS -->|run ID| R --> W
  W -->|claim, save, finish| DB
  W -->|read code, post review| GH
  W -->|prompt, no tools| LLM
```

One Python package, four processes. The API never calls a model. Workers never accept outside traffic.
PostgreSQL is the only source of truth: if Redis loses everything, the dispatcher fills it again.

## One review

```mermaid
sequenceDiagram
  participant G as GitHub
  participant A as API
  participant D as PostgreSQL
  participant W as Worker
  participant M as Model
  G->>A: pull_request webhook
  A->>A: check signature on raw bytes
  A->>D: event, run, outbox message (one commit)
  A-->>G: 202
  Note over D,W: dispatcher moves the message to the queue
  W->>D: claim run, get lease token
  W->>G: is this still the head commit?
  W->>G: diff and files at fixed commits
  W->>W: select files, parse, find context, run fixed checks
  W->>M: framed, untrusted code
  M-->>W: JSON
  W->>W: validate, remove duplicates, rank
  W->>D: findings and coverage
  W->>G: still the head commit?
  W->>D: publication = sending
  W->>G: one review with a hidden run marker
  W->>D: review and comment IDs, succeeded
```

## Run states

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> running: claimed
  running --> succeeded
  running --> pending: temporary error, or worker died
  running --> failed: permanent error, or out of attempts
  pending --> superseded: newer push
  running --> superseded: newer push or PR closed
  failed --> pending: manual retry
  superseded --> pending: same revision is current again
```

Database constraints enforce that only running runs hold a lease and only finished runs have an end time.

## Where things are

| Path in `backend/src/reviewer` | Contents |
|---|---|
| `api/webhooks.py` | Signature check and the one ingestion transaction |
| `api/auth.py` | GitHub sign-in, demo sign-in, `visible_repositories()` |
| `api/dashboard.py`, `api/ops.py` | Dashboard API; health and metrics |
| `jobs/outbox.py`, `jobs/dispatcher.py` | Durable hand-over to the queue |
| `jobs/runs.py` | Every state change, leases, retries, recovery, budgets |
| `jobs/retention.py` | Deletes reviews older than `RETENTION_DAYS`, run by the dispatcher |
| `jobs/pipeline.py` | One job from claim to published review |
| `analysis/` | Diff mapping, filters, Tree-sitter, context, checks, prompt, validation. No I/O |
| `github/client.py`, `github/publish.py` | GitHub adapter; comment text and markers |
| `github/fake_server.py` | Local stand-in for GitHub, for demo and tests |
| `llm/` | Provider interface, Anthropic, mock |

## Trust boundaries

| Input | Treated as | Defence |
|---|---|---|
| Webhook body | Untrusted until its signature matches | HMAC over raw bytes, size limit, strict fields |
| Code, comments, PR text | Hostile | Never run; framed as data; the model has no tools |
| Project files sent as context | Hostile | Left out if the pull request changes them; framed as data |
| Model output | Hostile | Schema, file, line and quote checks; text made inert before posting |
| IDs from the browser | Claims | Every query is limited to granted repositories; otherwise 404 |
| Markers in GitHub reviews | Can be copied by anyone | Accepted only from our App's bot user |

## Data model

```mermaid
erDiagram
  workspaces ||--o{ installations : has
  installations ||--o{ repositories : covers
  users ||--o{ memberships : ""
  workspaces ||--o{ memberships : ""
  users ||--o{ repository_grants : ""
  repositories ||--o{ repository_grants : ""
  repositories ||--o{ review_runs : ""
  webhook_events }o--o| review_runs : starts
  review_runs ||--o{ outbox_messages : ""
  review_runs ||--o{ findings : ""
  review_runs ||--o| publications : ""
  review_runs ||--o{ llm_calls : ""
  findings ||--o{ feedback : ""
  workspaces ||--o{ audit_logs : ""
```

Constraints that carry weight:
- `webhook_events.delivery_id` is unique, so a repeated delivery does nothing.
- `review_runs` is unique on repository, PR, base SHA, head SHA and analysis version.
- `publications.run_id` is the primary key, so a run has at most one review.
- `repositories (installation_id, workspace_id)` references `installations`, so a repository cannot sit
  in a workspace its installation does not belong to.
