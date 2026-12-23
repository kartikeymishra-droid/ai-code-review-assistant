"""Old review data is deleted; anything still in use is not."""

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text

from reviewer.config import Settings
from reviewer.db import transaction
from reviewer.jobs.retention import purge_once
from reviewer.models import (
    Finding,
    LLMCall,
    OutboxMessage,
    Publication,
    ReviewRun,
    RunStatus,
    WebhookEvent,
)

from .conftest import make_repo

NOTHING = {"runs": 0, "events": 0}


def count(model):
    with transaction() as session:
        return session.scalar(select(func.count()).select_from(model))


def age(run, days):
    with transaction() as session:
        session.execute(
            text("UPDATE review_runs SET finished_at = now() - make_interval(days => :d) "
                 "WHERE id = :id"), {"d": days, "id": run.id},
        )  # fmt: skip
        session.execute(
            text("UPDATE webhook_events SET received_at = now() - make_interval(days => :d) "
                 "WHERE run_id = :id"), {"d": days, "id": run.id},
        )  # fmt: skip


def test_old_review_is_deleted_with_everything_attached(world, repo, settings):
    world.push(repo)
    world.work()
    (run,) = world.runs()
    assert run.findings and run.publication and run.llm_calls
    age(run, 89)
    assert purge_once(settings) == NOTHING
    age(run, 91)
    assert purge_once(settings) == {"runs": 1, "events": 1}
    for model in (ReviewRun, Finding, Publication, LLMCall, OutboxMessage, WebhookEvent):
        assert count(model) == 0, model
    assert purge_once(settings) == NOTHING


def test_active_pull_request_keeps_its_history(world, repo, settings):
    world.push(repo, 0)
    world.work()
    world.push(repo, 1, action="synchronize")
    old = world.runs()[0]
    age(old, 200)
    assert purge_once(settings)["runs"] == 0  # the newer run is waiting
    world.work()
    assert purge_once(settings)["runs"] == 0  # the newer run is recent
    assert len(world.reviews()) == 1  # and its findings were known, so not posted again


def test_another_pull_request_does_not_keep_old_data(world, repo, github, settings):
    other = make_repo("blog", repo_id=2)
    github.repos[other.full_name] = other
    world.push(repo)
    world.push(other)
    world.work()
    runs = world.runs()
    age(runs[0], 200)
    assert purge_once(settings)["runs"] == 1
    assert [r.id for r in world.runs()] == [runs[1].id]


def test_recent_event_outlives_its_deleted_run(world, repo, settings):
    world.push(repo)
    world.work()
    (run,) = world.runs()
    age(run, 91)
    world.push(repo, action="reopened")  # a fresh delivery for the already reviewed revision
    assert purge_once(settings) == {"runs": 1, "events": 1}
    with transaction() as session:
        assert session.scalars(select(WebhookEvent)).one().run_id is None


def test_zero_keeps_everything_and_unfinished_runs_are_never_deleted(world, repo, settings):
    world.push(repo)
    assert purge_once(settings) == NOTHING
    world.work()
    (run,) = world.runs()
    assert run.status == RunStatus.SUCCEEDED
    age(run, 5000)
    assert purge_once(settings.model_copy(update={"retention_days": 0})) == NOTHING


def test_too_short_retention_is_refused():
    with pytest.raises(ValidationError, match="RETENTION_DAYS"):
        Settings(retention_days=3)
