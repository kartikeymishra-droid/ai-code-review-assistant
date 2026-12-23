# Interview guide

Short answers, with the code that backs them. Paths are in `backend/src/reviewer`. Read the code before
you use an answer: follow-up questions will go one level deeper than this page.

## In 30 seconds

> A GitHub App that reviews Python pull requests with a language model. The model call is the small part.
> Most of the work is in the parts around it: never losing or repeating a review when something crashes,
> refusing model claims that do not match the code, treating the code itself as hostile, and keeping each
> customer's data apart.

## Request flow

1. GitHub sends a webhook. We check an HMAC of the **raw** body in constant time (`api/webhooks.py`).
2. One transaction stores the event, the run and an outbox message. We answer 202.
3. The dispatcher moves the message to Redis. A worker claims the run.
4. The worker checks the head commit, fetches the diff and files by SHA, and runs the analysis.
5. It validates the results, checks the head again, and posts one review.

**Why not analyse inside the webhook?** GitHub waits 10 seconds. A review can take minutes.

**Why check the head twice?** Before, to avoid paying for a stale revision. After, because someone may
have pushed in the meantime. A small gap remains, so the review is also pinned to its commit.

**Why the compare endpoint and not the PR's file list?** The file list describes the PR as it is now.
Comparing two SHAs cannot change under us.

## Data model

**What identifies a run?** Repository, PR, base SHA, head SHA and analysis version, as a unique constraint.
Reopening a PR does not review the same commit twice. A new analysis version may.

**Why both memberships and repository grants?** Being in an organization does not give access to all its
repositories. `visible_repositories()` in `api/auth.py` requires both, and every query uses it.

**Why 404 and not 403 for someone else's run?** 403 would confirm that it exists.

## Idempotency

| What repeats | What stops it |
|---|---|
| Webhook delivery | Unique delivery ID |
| Another event for the same commit | Unique revision |
| Queue message | Conditional claim: only one `UPDATE ... WHERE status = 'pending'` wins |
| Worker that wakes up late | Lease token checked on every write |
| Post to GitHub | `sending` row, hidden marker, search before sending again |
| Same finding after another push | Fingerprint of path, category, function and quoted code |

**Is it exactly-once?** No. Inside PostgreSQL, effects happen once. Toward GitHub it is at-least-once with
reconciliation. If GitHub accepts a review but does not list it yet when we look, we could post twice.

**What if the marker is copied by someone else?** We only accept it from our App's bot user.

## Context retrieval

Tree-sitter finds the changed functions. For each we add imports, the class header, definitions of called
names, and tests that mention the function (`analysis/context.py`). Everything has a size limit, and whatever
does not fit is reported in the coverage list.

**Is that semantic analysis?** No. It matches names. It can pick the wrong target when a name is reused, and
the prompt tells the model so.

**Why no vector database?** The question is "what does this call refer to", and names answer that directly.
Similarity search adds cost and an index to keep fresh. I would try it only if an evaluation showed that
missing context causes missed defects.

**Why Tree-sitter and not Python's `ast`?** It gives a usable tree for broken code, and it can support other
languages later.

## Prompt injection

Assume the model can be fooled, and limit what that achieves.

1. **Framing** (`analysis/prompt.py`). Instructions are only in the system prompt. Every untrusted line has
   a prefix we add, so code cannot imitate our markers.
2. **No abilities.** The model has no tools and no credentials. It can only return JSON.
3. **Validation** (`analysis/findings.py`). Invented files, lines or quotes are dropped.
4. **Inert text** (`github/publish.py`). Mentions, links, images, HTML and suggested changes are disabled
   before posting.

**What is left?** Injected text can still talk the model into **missing** a real defect. The fixed checks do not
read instructions, so they still fire, but they cover few patterns. Say this openly. The test
`test_compromised_model_cannot_ping_link_or_embed` covers the case where the model is fully controlled.

## Evaluation

18 synthetic changes: defects, clean code, and injection. Matching needs the same file, the same category and
overlapping lines, one to one.

**The numbers?** Precision 0.909 and recall 0.833 with the mock. Do not present these as AI quality: the mock is
a few regular expressions written next to the corpus. They show that the pipeline and the scorer work.

**What would real evidence look like?** Real pull requests with known bugs, labelled by people who did not build
the tool, several runs per case because models vary, and results split by category. In production: the share of
findings marked useful, and false positives per pull request. Feedback is biased, since few people click.

**Which matters more, precision or recall?** Precision. People stop reading a tool that is often wrong.

## Scaling

- **First limit:** model rate limits and time per call. Workers mostly wait, so add workers.
- **Then:** GitHub's rate limits, which count per installation. A busy organization slows only itself.
- **Dispatcher:** several can run at once, thanks to `SKIP LOCKED`.
- **Fairness:** daily limits per repository exist. One busy repository can still fill the queue for a while. The
  next step would be a limit on parallel runs per installation.
- **Database:** the first tables to grow are events, outbox and findings. The dispatcher
  deletes a pull request's reviews in small batches once all of them are older than `RETENTION_DAYS`. Active pull
  requests keep their history, because it stops known findings from being posted again.

## Cost

Limits on files, context, requests per review, output, attempts, and tokens per repository per day. Usage is
saved after every call, so failed attempts count too. Finished analysis is kept, so a publishing retry does not
pay again. Lockfiles, generated and vendored files are never sent.

**How to make it cheaper?** Measure first with the evaluation. Then try lower effort or a smaller model, or skip
the model for trivial changes. The provider interface makes that a small change.

## Failure recovery

| Failure | What happens |
|---|---|
| Redis is down | Webhooks are still stored. The dispatcher sends them later |
| Redis loses its data | Pending runs with no recent message are queued again |
| Worker is killed | The lease expires and the run is tried again |
| GitHub or model error 5xx, timeout, 429 | Retry with growing, random delays, never earlier than `Retry-After` |
| 401, 403, 404 | Fail at once with a clear code. Retry by hand |
| Crash right after posting | The next attempt finds the marker and adopts the review |
| Model returns nonsense | Ask once more. Then fail, because an empty result would look like "all clear" |

`scripts/failure_drills.py` shows the first and third on real containers.

**Why random delays?** After an outage, everything would otherwise retry at the same moment.

## Bugs found while building it

Good material, because they are real:

- **Unchanged code was reviewed.** Blank lines between functions opened a 12-line window that reached into the
  function above. The end-to-end check caught it; the unit tests had not. Now `_module_regions()`.
- **Every unknown error looked like a network problem.** The GitHub library wraps all exceptions, so a bad date
  format was reported as "could not reach GitHub". `_translate()` now looks at the cause.

## What I would do next

1. Run against real GitHub and a real model, then grow the evaluation from real pull requests.
2. Delete old findings and events on a schedule.
3. Limit parallel runs per installation.
4. Re-check GitHub access during long sessions.
