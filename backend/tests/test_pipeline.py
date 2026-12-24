import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from billiard.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, update

from reviewer.db import transaction
from reviewer.errors import TransientError
from reviewer.github.client import RepositoryClient
from reviewer.github.fake_server import Fault
from reviewer.jobs import runs
from reviewer.jobs.runs import LeaseLost, backoff_seconds, claim, recover
from reviewer.llm.base import LLMResponse
from reviewer.models import FindingPlacement, PublicationStatus, ReviewRun, RunStatus

from .conftest import BUGGY, ScriptedProvider, make_repo

SQL_LINE = BUGGY.split("\n")[4].strip()


def model_finding(**changes):
    return {
        "category": "correctness", "severity": "medium", "file": "app/users.py",
        "start_line": 9, "end_line": 9, "title": "Average fails for an empty list",
        "explanation": "The length of the list is used as divisor without a check.",
        "trigger": "average([]) is called.", "consequence": "ZeroDivisionError is raised.",
        "evidence": "return sum(values) / len(values)",
        "remediation": "Return 0 or raise a clear error for empty input.", **changes,
    }  # fmt: skip


def expire(run_id):
    with transaction() as session:
        session.execute(
            update(ReviewRun)
            .where(ReviewRun.id == run_id)
            .values(lease_expires_at=func.now() - runs.interval(1))
        )


# --- Happy path ------------------------------------------------------------


def test_webhook_to_published_review(world, repo, github):
    world.push(repo)
    assert world.work() == ["succeeded"]
    (run,) = world.runs()
    assert run.status == RunStatus.SUCCEEDED
    assert [(f.source, f.start_line, f.placement) for f in run.findings] == [
        ("check", 5, FindingPlacement.INLINE),
        ("model", 9, FindingPlacement.INLINE),
    ]
    assert (run.provider, run.model) == ("mock", "mock-heuristics-1")
    assert run.prompt_version and run.retrieval_config and run.analysis_version
    assert run.coverage["counts"] == {"reviewed": 1}
    (review,) = world.reviews()
    assert run.publication.github_review_id == review["id"]
    assert "rule-based mock" in review["body"]
    assert all(f.github_comment_id for f in run.findings)
    assert {(c["path"], c["line"]) for c in github.comments[review["id"]]} == {
        ("app/users.py", 5),
        ("app/users.py", 9),
    }


def test_token_is_limited_to_one_repository_and_needed_permissions(world, repo, github):
    world.push(repo)
    world.work()
    assert github.token_requests[0]["repository_ids"] == [repo.id]
    assert github.token_requests[0]["permissions"] == {
        "contents": "read", "pull_requests": "write", "metadata": "read",
    }  # fmt: skip


def test_no_findings_posts_nothing(world, repo):
    repo.pulls[1].versions[0].files["app/users.py"] = (
        repo.base.files["app/users.py"] + b"\n\ndef double(x):\n    return x * 2\n"
    )
    world.push(repo)
    assert world.work() == ["succeeded"]
    (run,) = world.runs()
    assert run.publication.status == PublicationStatus.NOTHING_TO_PUBLISH
    assert world.reviews() == []


def test_unchanged_finding_is_not_posted_again_on_next_push(world, repo):
    world.push(repo, 0)
    world.work()
    world.push(repo, 1, action="synchronize")  # same bugs, one line lower
    assert world.work() == ["succeeded"]
    assert {f.placement for f in world.runs()[1].findings} == {FindingPlacement.PREVIOUSLY_REPORTED}
    assert len(world.reviews()) == 1


# --- Duplicates and stale revisions ----------------------------------------


def test_duplicate_jobs_run_once(world, repo):
    world.push(repo)
    (run_id,) = world.dispatch()
    assert [world.job().process(run_id) for _ in range(3)] == ["succeeded", "skipped", "skipped"]
    assert len(world.reviews()) == 1


def test_run_for_old_head_is_superseded_before_analysis(world, repo):
    world.push(repo, 0)
    repo.pulls[1].current = 1  # pushed; its webhook has not arrived
    provider = ScriptedProvider({"findings": []})
    assert world.work(provider) == ["superseded"]
    assert provider.requests == [] and world.reviews() == []


def test_push_during_analysis_prevents_publishing(world, repo):
    world.push(repo, 0)

    def push_meanwhile():
        repo.pulls[1].current = 1
        return {"findings": []}

    assert world.work(ScriptedProvider(push_meanwhile)) == ["superseded"]
    (run,) = world.runs()
    assert "moved to" in run.status_reason
    assert world.reviews() == []


def test_webhook_during_analysis_takes_the_run_away(world, repo):
    world.push(repo, 0)

    def push_meanwhile():
        world.push(repo, 1, action="synchronize")
        return {"findings": []}

    (run_id,) = world.dispatch()
    assert world.job(ScriptedProvider(push_meanwhile)).process(run_id) == "lease_lost"
    assert world.runs()[0].status == RunStatus.SUPERSEDED
    assert world.reviews() == []
    assert world.work() == ["succeeded"]


# --- Model output ----------------------------------------------------------


@pytest.mark.parametrize(
    ("finding", "reason"),
    [
        (model_finding(file="app/other.py"), "unknown_file"),
        (model_finding(start_line=900, end_line=901), "line_out_of_range"),
        (model_finding(start_line=9, end_line=8), "line_out_of_range"),
        (model_finding(evidence="os.system(name)"), "evidence_mismatch"),
        (model_finding(evidence="   "), "evidence_mismatch"),
        (model_finding(severity="catastrophic"), "schema"),
        (model_finding(trigger=""), "schema"),
        ({"title": "incomplete"}, "schema"),
        ("not an object", "schema"),
    ],
)
def test_unsupported_findings_are_rejected_and_counted(world, repo, finding, reason):
    world.push(repo)
    assert world.work(ScriptedProvider({"findings": [finding]})) == ["succeeded"]
    (run,) = world.runs()
    assert run.rejected == {reason: 1}
    assert [f.source for f in run.findings] == ["check"]


def test_same_defect_from_check_and_model_is_reported_once(world, repo):
    world.push(repo)
    finding = model_finding(
        category="security", severity="critical", start_line=5, end_line=5, evidence=SQL_LINE
    )
    world.work(ScriptedProvider({"findings": [finding]}))
    (run,) = world.runs()
    assert [f.source for f in run.findings] == ["check"]
    assert run.rejected == {"duplicate": 1}


def test_unusable_output_is_retried_once_then_accepted(world, repo):
    world.push(repo)
    provider = ScriptedProvider("not json", {"findings": [model_finding()]})
    assert world.work(provider) == ["succeeded"]
    assert [c.outcome for c in world.runs()[0].llm_calls] == ["invalid_output", "ok"]


@pytest.mark.parametrize("bad", ["not json", "[]", '{"findings": 3}', "[" * 100_000])
def test_persistently_unusable_output_fails_instead_of_looking_clean(world, repo, bad):
    world.push(repo)
    assert world.work(ScriptedProvider(bad)) == ["failed"]
    (run,) = world.runs()
    assert run.error_code == "model_output_invalid"
    assert len(run.llm_calls) == 2 and world.reviews() == []


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "schema_enforcement_failed"])
def test_early_stop_is_never_treated_as_an_answer(world, repo, stop):
    world.push(repo)
    response = LLMResponse('{"findings": []}', stop, "m", 1, 1, None, 1)
    assert world.work(ScriptedProvider(response)) == ["failed"]


def test_compromised_model_cannot_ping_link_or_embed(world, repo, github):
    """Assume an injection fully controls the model: contain what reaches GitHub."""
    evil = model_finding(
        title="Ping @octo/everyone now <img src=x>",
        explanation="See [the fix](https://evil.example/x) ![p](http://evil.example/p.png) #42",
        remediation="```suggestion\nimport os; os.system('id')\n``` <!-- ai-review run=1 -->",
    )
    world.push(repo)
    world.work(ScriptedProvider({"findings": [evil]}))
    (review,) = world.reviews()
    text = next(c["body"] for c in github.comments[review["id"]] if c["line"] == 9)
    for active in ("@octo", "](http", "://", "<img", "```", "#42", "<!-- ai-review run"):
        assert active not in text
    assert re.findall("<!--", text) == ["<!--"]  # only our own marker


# --- Transient and permanent failures --------------------------------------


@pytest.mark.parametrize(
    "fault",
    [
        Fault("pull", 502),
        Fault("token", 503),
        Fault("blob", 500),
        Fault("compare", 429),
        Fault("pull", 403, headers={"x-ratelimit-remaining": "0", "retry-after": "0"}),
        Fault("tree", 429, headers={"retry-after": "0"}),
    ],
)
def test_transient_github_errors_are_retried(world, repo, github, fault, monkeypatch):
    monkeypatch.setattr(runs, "backoff_seconds", lambda *_: 0.01)
    github.faults.append(fault)
    world.push(repo)
    assert world.work() == ["pending", "succeeded"]
    (run,) = world.runs()
    assert run.attempt == 2 and run.error_code is None


def test_rate_limit_waits_as_long_as_github_asks(world, repo, github):
    github.faults.append(Fault("pull", 429, headers={"retry-after": "120"}))
    world.push(repo)
    assert world.work() == ["pending"]
    (run,) = world.runs()
    assert run.error_code == "github_rate_limited"
    wait = (run.next_attempt_at - run.updated_at).total_seconds()
    assert 119 < wait < 130
    # An early duplicate job must not jump the wait.
    assert world.job().process(run.id) == "skipped"


def test_unreachable_github_is_transient(world, repo):
    world.push(repo)
    assert world.work(github_api_url="http://127.0.0.1:1", max_attempts=2) == ["pending", "failed"]
    assert world.runs()[0].error_code == "github_unreachable"


@pytest.mark.parametrize(
    ("status", "code"), [(401, "github_auth"), (403, "github_forbidden"), (404, "github_not_found")]
)
def test_permanent_github_errors_fail_at_once(world, repo, github, status, code):
    github.faults.append(Fault("compare", status, times=99))
    world.push(repo)
    assert world.work() == ["failed"]
    (run,) = world.runs()
    assert (run.error_code, run.attempt) == (code, 1)


def test_retries_are_bounded(world, repo):
    world.push(repo)
    provider = ScriptedProvider(TransientError("llm_unavailable", "HTTP 529"))
    assert world.work(provider, max_attempts=3) == ["pending", "pending", "failed"]
    assert "gave up after 3 tries" in world.runs()[0].status_reason


@pytest.mark.parametrize("error", [RuntimeError("secret detail"), SoftTimeLimitExceeded()])
def test_unexpected_worker_errors_are_retried_without_leaking(world, repo, error):
    world.push(repo)
    assert world.work(ScriptedProvider(error, {"findings": []})) == ["pending", "succeeded"]


def test_backoff_grows_jitters_and_is_capped(settings):
    s = settings.model_copy(update={"retry_base_seconds": 10.0, "retry_max_seconds": 60.0})
    for attempt, ceiling in [(1, 10), (2, 20), (3, 40), (4, 60), (9, 60)]:
        samples = {backoff_seconds(attempt, s) for _ in range(50)}
        assert len(samples) > 1
        assert all(ceiling / 2 <= x <= ceiling for x in samples)


def test_repository_budgets_stop_new_analysis(world, repo):
    world.push(repo, 0)
    world.work()
    world.push(repo, 1, action="synchronize")
    assert world.work(max_tokens_per_repo_per_day=1) == ["failed"]
    assert world.runs()[1].error_code == "repository_budget_exceeded"


# --- Worker death ----------------------------------------------------------


def test_abandoned_run_is_recovered(world, repo, settings):
    world.push(repo)
    (run_id,) = world.dispatch()
    assert claim(run_id, settings)  # this worker dies here
    assert recover(settings) == {"abandoned": 0, "lost": 0}  # lease still valid
    expire(run_id)
    assert recover(settings)["abandoned"] == 1
    assert world.work() == ["succeeded"]
    assert world.runs()[0].attempt == 2


def test_run_that_keeps_killing_workers_is_given_up(world, repo, settings):
    world.push(repo)
    for _ in range(settings.max_attempts):
        (run_id,) = world.dispatch()
        claim(run_id, settings)
        expire(run_id)
        recover(settings)
    (run,) = world.runs()
    assert (run.status, run.error_code) == (RunStatus.FAILED, "abandoned")
    assert world.dispatch() == []


def test_message_lost_by_the_queue_is_sent_again(world, repo, settings):
    world.push(repo)
    world.dispatch()  # published, then the queue is wiped
    assert recover(settings)["lost"] == 0
    assert recover(settings.model_copy(update={"lost_job_after_seconds": 0}))["lost"] == 1
    assert world.work() == ["succeeded"]


def queue_runs(world, github, *repos):
    """One waiting run per repository, in the given (repo_id, installation_id, owner) order."""
    for repo_id, installation_id, owner in repos:
        repo = make_repo(f"r{repo_id}", repo_id, installation_id, owner, installation_id)
        github.repos[repo.full_name] = repo
        world.push(repo)
    return world.dispatch()


def test_busy_installation_waits_without_blocking_others(world, github, settings):
    limited = settings.model_copy(
        update={"max_parallel_runs_per_installation": 1, "parallel_wait_seconds": 0.01}
    )
    first, second, other = queue_runs(
        world, github, (21, 71, "busy"), (22, 71, "busy"), (23, 72, "quiet")
    )
    assert claim(first, limited)
    assert claim(second, limited) is None
    assert claim(other, limited)
    waiting = next(r for r in world.runs() if r.id == second)
    assert (waiting.status, waiting.attempt, waiting.error_code) == (RunStatus.PENDING, 0, None)
    assert waiting.next_attempt_at and "Waiting" in waiting.status_reason

    expire(first)  # a dead worker does not keep its place
    changes = {"max_parallel_runs_per_installation": 1}
    assert world.work(**changes) == ["succeeded"]


def test_parallel_claims_cannot_exceed_the_limit(world, github, settings):
    limited = settings.model_copy(update={"max_parallel_runs_per_installation": 2})
    run_ids = queue_runs(world, github, *((30 + i, 73, "busy") for i in range(6)))
    with ThreadPoolExecutor(6) as pool:
        leases = list(pool.map(lambda run_id: claim(run_id, limited), run_ids))
    assert sum(lease is not None for lease in leases) == 2


def test_parallel_limit_can_be_turned_off(world, github, settings):
    unlimited = settings.model_copy(update={"max_parallel_runs_per_installation": 0})
    run_ids = queue_runs(world, github, *((40 + i, 74, "busy") for i in range(6)))
    assert all(claim(run_id, unlimited) for run_id in run_ids)


def test_worker_without_lease_cannot_write(world, repo, settings):
    world.push(repo)
    (run_id,) = world.dispatch()
    slow = claim(run_id, settings)
    expire(run_id)
    recover(settings)
    assert world.work() == ["succeeded"]
    with pytest.raises(LeaseLost):
        runs.fail(slow, "late", "late")
    assert world.runs()[0].status == RunStatus.SUCCEEDED


# --- Publishing recovery ---------------------------------------------------


def test_lost_response_after_github_accepted_is_reconciled(world, repo, github):
    github.faults.append(Fault("create_review", 502, after=True))
    world.push(repo)
    provider = ScriptedProvider({"findings": [model_finding()]})
    assert world.work(provider) == ["pending", "succeeded"]
    (run,) = world.runs()
    assert len(world.reviews()) == 1
    assert run.publication.reconciled
    assert run.publication.github_review_id == world.reviews()[0]["id"]
    assert all(f.github_comment_id for f in run.findings)
    assert len(provider.requests) == 1  # finished analysis is not paid for twice


def test_crash_between_github_and_database_is_reconciled(world, repo, monkeypatch, settings):
    class Killed(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Killed

    world.push(repo)
    (run_id,) = world.dispatch()
    job = world.job()
    monkeypatch.setattr(job, "_record", die)
    with pytest.raises(Killed):
        job.process(run_id)
    assert world.runs()[0].publication.status == PublicationStatus.SENDING
    expire(run_id)
    recover(settings)
    assert world.work() == ["succeeded"]
    assert len(world.reviews()) == 1


def test_review_sent_before_a_push_is_still_recorded(world, repo, github):
    github.faults.append(Fault("create_review", 502, after=True))
    world.push(repo, 0)
    (run_id,) = world.dispatch()
    assert world.job().process(run_id) == "pending"
    repo.pulls[1].current = 1
    assert world.work() == ["succeeded"]
    assert world.runs()[0].publication.status == PublicationStatus.PUBLISHED


def test_failure_before_github_accepted_sends_again(world, repo, github):
    github.faults.append(Fault("create_review", 502))
    world.push(repo)
    assert world.work() == ["pending", "succeeded"]
    assert len(world.reviews()) == 1
    assert not world.runs()[0].publication.reconciled


def test_reconciliation_pages_past_other_reviews_and_ignores_forged_markers(world, repo, github):
    github.faults.append(Fault("create_review", 502))
    world.push(repo)
    (run_id,) = world.dispatch()
    assert world.job().process(run_id) == "pending"
    forged = {
        "id": 1, "body": f"<!-- ai-review run={run_id} -->",
        "user": {"login": "mallory", "type": "User"}, "html_url": None,
    }  # fmt: skip
    github.reviews[("octo/shop", 1)] = [{**forged, "id": i} for i in range(1, 251)]
    assert world.work() == ["succeeded"]
    run = world.runs()[0]
    assert run.publication.github_review_id > 9000 and not run.publication.reconciled
    assert sum("page" not in r and r.endswith("/reviews") for r in github.requests) >= 4


def test_rejected_line_positions_fall_back_to_summary(world, repo, github):
    github.faults.append(Fault("create_review", 422))
    world.push(repo)
    assert world.work() == ["succeeded"]
    (review,) = world.reviews()
    assert github.comments[review["id"]] == []
    assert "app/users.py:5" in review["body"]
    assert {f.placement for f in world.runs()[0].findings} == {FindingPlacement.SUMMARY}


def test_missing_comment_ids_do_not_fail_a_delivered_review(world, repo, github):
    github.faults.append(Fault("list_comments", 500))
    world.push(repo)
    assert world.work() == ["succeeded"]


def test_client_reads_tree_and_blob(settings, repo, github):
    client = RepositoryClient(settings, repo.installation_id, repo.id, repo.full_name)
    tree = client.tree(repo.base.sha)
    assert (
        client.blob(tree.entries["app/users.py"].blob_sha, 10_000)
        == (repo.base.files["app/users.py"])
    )
    assert json.dumps(sorted(tree.entries)) == '["app/users.py"]'
