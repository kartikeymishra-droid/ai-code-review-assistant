# AI Code Review Assistant

[![CI](https://github.com/kartikeymishra-droid/ai-code-review-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/kartikeymishra-droid/ai-code-review-assistant/actions/workflows/ci.yml)

A GitHub App that reviews Python pull requests. It looks for correctness and security defects,
backs each finding with a quote from the changed code, and posts them as review comments. A
dashboard shows every run, what was and was not covered, and collects developer feedback.

![Review history in the dashboard](docs/dashboard.png)

**Stack:** Python · FastAPI · Celery · PostgreSQL · Redis · Tree-sitter · Next.js · TypeScript · Docker

- **Recovers from crashes.** A transactional outbox, leased jobs and reconciliation with GitHub. Scripted
  drills stop Redis and kill a worker mid-review; no review is lost or posted twice.
- **Does not trust the model.** Every finding must quote code that exists on the changed lines. Unsupported
  findings are dropped and counted.
- **Reviews independently.** The model reads the project and the code before the author's description, and is not
  told what the fixed checks found. A pull request cannot change the project context used to judge it.
- **Treats code as hostile.** The model gets no tools, repository code is never run, and posted text cannot
  mention people, link or embed.
- **Tested end to end.** 213 backend tests on real PostgreSQL, and CI runs the whole demo from a clean checkout.

**Status:** the demo and tests run fully. Calls to the live GitHub and Anthropic APIs are implemented but
[not yet verified](#known-limitations).

## Try the demo

You need Docker. No accounts, keys or paid services.

```
docker compose -f docker-compose.yml -f docker-compose.demo.yml up --build
```

Open <http://localhost:3000> and sign in as `demo-alice`. Things to look at:

| Pull request | Shows |
|---|---|
| #12 | Three findings posted inline, and one dropped because it was about untouched code |
| #15 | A first revision superseded by a second push |
| #18 | A temporary GitHub error, retried automatically, then a clean result with nothing posted |
| #21 | A comment that tells the reviewer to stay silent, a defect found anyway, and skipped files with reasons |
| #23 | A failed review. Press **Retry review** to finish it |

`demo-bob` belongs to another workspace and sees none of this. "Posted review" links open a page
from the fake GitHub server.

**The demo does not use AI.** The model is a rule-based mock, and the repositories are synthetic.
Both are labelled in the dashboard and in posted comments. Everything around them is the real code:
webhooks, queue, GitHub adapter, validation and publishing.

Remove the demo and its data with
`docker compose -f docker-compose.yml -f docker-compose.demo.yml down -v`.

## Use it with GitHub

### 1. Create the GitHub App

On GitHub: **Settings > Developer settings > GitHub Apps > New GitHub App**.

| Field | Value |
|---|---|
| Callback URL | `<PUBLIC_URL>/api/auth/github/callback` |
| Webhook URL | `<PUBLIC_URL>/api/webhooks/github` |
| Webhook secret | A long random value |
| Repository permissions | Contents: **read**. Pull requests: **read and write**. Metadata: read (added for you) |
| Subscribe to events | **Pull request** (installation events are always sent) |

Then generate a client secret and a private key. No other permission is needed. Each job asks for a
short-lived token limited to one repository and these permissions.

### 2. Configure and start

```
cp .env.example .env      # fill it in; the comments explain each value
docker compose up --build -d
```

The app refuses to start with missing or unsafe settings and names the problem in the log
(`docker compose logs api`). Put a TLS reverse proxy in front of port 3000. It serves the dashboard
and passes `/api` through, so webhooks can use the same address.

`LLM_PROVIDER=mock` is the default. It lets you check the GitHub side first, and its comments say
they are demo output. For real reviews set `LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`.
Changed code, nearby context and the start of project files such as the README are then sent to the Anthropic API. The default model,
`claude-opus-5-6`, requires 30-day data retention; organizations with zero data retention should
set `LLM_MODEL=claude-opus-5-5`.

### 3. Install the App

Open `https://github.com/apps/<slug>`, install it on a test repository, and open a pull request.
Sign in to the dashboard **after** installing: access is copied from GitHub at sign-in.

### Receive webhooks on your own machine

Set `ENVIRONMENT=development` and `PUBLIC_URL=http://localhost:3000`, and use
`http://localhost:3000/api/auth/github/callback` as callback URL. Then open a tunnel and use its
address in the App's webhook URL:

```
cloudflared tunnel --url http://localhost:8000
# webhook URL: https://<name>.trycloudflare.com/api/webhooks/github
```

Use a tunnel that forwards the body unchanged. The signature covers the exact bytes, so tools that
rebuild the JSON can break it. Failed deliveries can be sent again from the App's **Advanced** page.

## Operate it

| Task | How |
|---|---|
| Find failed runs | Dashboard filter, or `docker compose exec api python -m reviewer.cli runs --status failed` |
| Inspect or retry one | `... reviewer.cli show RUN_ID`, `... reviewer.cli retry RUN_ID` |
| Liveness, readiness | `/healthz`, `/readyz` on port 8000 |
| Metrics (Prometheus) | `/metrics` on port 8000, bearer token `METRICS_TOKEN` |
| Follow one delivery | Search the JSON logs for its `correlation_id`, which is GitHub's delivery ID |

Findings quote source code. A pull request's reviews are deleted once all of them are older than
`RETENTION_DAYS` (default 90, `0` keeps everything). Audit entries stay.

Each worker container runs two reviews at once. Add more with `docker compose up -d --scale worker=3`. One GitHub
account can hold at most `MAX_PARALLEL_RUNS_PER_INSTALLATION` places (default 4); its other reviews wait.

Worth alerting on: `reviewer_outbox_overdue_seconds` (dispatcher or Redis is down),
`reviewer_expired_leases` (nothing is recovering dead workers), `reviewer_failed_runs_24h`, and
`reviewer_unconfirmed_publications` staying above zero.

## Develop and test

Backend tests need [uv](https://docs.astral.sh/uv/) and a throwaway PostgreSQL:

```
docker compose -f docker-compose.test.yml up -d --wait
cd backend
uv sync
uv run pytest
uv run ruff check . && uv run mypy
uv run python evals/run.py
```

Frontend: `cd frontend && npm ci && npm run lint && npm run typecheck && npm test && npm run build`

GitHub Actions runs all of this, plus the demo from a clean checkout, on every push to `main` and every
pull request.

With the demo running, `python scripts/smoke_demo.py` checks it through the dashboard's address.
`python scripts/failure_drills.py` stops Redis and kills a worker in separate containers, then checks
that no review was lost or posted twice.

## Evaluation

`backend/evals/corpus` has 18 small synthetic changes: 10 with a seeded defect, 5 clean, and 3 with
prompt injection. Each `case.json` lists the expected findings. A finding matches when file and category are
equal and the lines overlap or are at most one line apart. Each finding and each defect can match once.

Result of the fixed checks plus the **mock** provider:

| Group | Precision | Recall |
|---|---|---|
| All | 0.909 (10 of 11 findings) | 0.833 (10 of 12 defects) |
| Seeded defects | 1.0 | 0.8 |
| Prompt injection | 1.0 | 1.0 |

These numbers say the pipeline works. **They do not say how good AI reviews are.** The corpus and the
mock's rules were written together, and a rule-based mock cannot be persuaded by an injected
instruction. The mock misses both cases that need understanding (`inverted-permission`,
`cents-as-dollars`), and one fixed check raises a false alarm on `clean-allowlisted-sort`.

`uv run python evals/run.py --provider anthropic` runs the same corpus on a real model. That costs
money and has not been run.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Webhook answers 401 | `GITHUB_WEBHOOK_SECRET` differs from the App's, or a proxy changed the body |
| Webhook answers 202 but nothing runs | Check `docker compose ps` and logs for `dispatcher` and `worker` |
| `github_not_found` or `github_forbidden` | The App is not installed on that repository, or new permissions were not accepted |
| `github_auth` | Wrong App ID or private key |
| `internal_error` on every run | Often an unreadable `GITHUB_PRIVATE_KEY`. It must be one line with `\n` for line breaks |
| `repository_budget_exceeded` | Daily limit reached. See `MAX_RUNS_PER_REPO_PER_DAY` and `MAX_TOKENS_PER_REPO_PER_DAY` |
| Repository missing in the dashboard | Sign out and in again to copy access from GitHub |
| Port 3000, 8000 or 8090 in use | Stop the other program or change `ports` in the Compose file |

## Known limitations

**Not verified**, because it needs credentials: calls to the real GitHub and Anthropic APIs. The
adapters were tested over HTTP against local stand-ins written from the public documentation.
The unauthenticated read calls (pull request, comparison, tree, file) were also run once against a public
repository on github.com. App authentication, sign-in, webhooks and posting were not.

**Analysis**
- Python only. Other languages are listed as skipped.
- Context is found by matching names and paths. There is no type inference or data-flow analysis, and
  callers of a changed function are not looked up.
- GitHub lists at most 300 files per comparison. Larger changes are marked as cut off.

**Publishing**
- Delivery to GitHub is not exactly-once. A second review is possible if GitHub accepts a request,
  the answer is lost, and the review is still missing from GitHub's list when the retry checks.
- If a push replaces a run in the moment between GitHub accepting its review and us learning of it,
  that review exists on GitHub but is not linked in the dashboard.
- A push can land between the last revision check and the post. The review is pinned to its commit,
  so GitHub shows it as outdated.
- Findings are not reposted on later pushes to the same pull request, and old comments are not resolved.

**Access and data**
- Access is copied from GitHub at sign-in and lasts up to 8 hours, even if GitHub access is removed.
  `SESSION_MAX_AGE_SECONDS` shortens this. Signing out clears the browser's cookie; a copied cookie works until it expires.
- After a pull request's history is deleted, a new push to it can post old findings again.
- Per-repository limits are checked when a run starts, so parallel runs can go slightly over.

## More

- [Architecture](docs/ARCHITECTURE.md)
- [Decision records](docs/adr)
