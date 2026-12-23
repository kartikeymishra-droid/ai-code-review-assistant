import json
import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from reviewer.api.webhooks import ingest, signature_is_valid
from reviewer.db import transaction
from reviewer.demo import pull_request_payload, signed_headers
from reviewer.jobs.outbox import dispatch_once
from reviewer.models import OutboxMessage, ReviewRun, RunStatus, WebhookEvent

from .conftest import T0, WEBHOOK_SECRET


def count(model):
    with transaction() as session:
        return session.scalar(select(func.count()).select_from(model))


def test_signature_matches_github_documented_example():
    # From docs.github.com, "Validating webhook deliveries".
    signature = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    secret = "It's a Secret to Everybody"
    assert signature_is_valid(secret, b"Hello, World!", signature)
    assert not signature_is_valid(secret, b"Hello, World", signature)


@pytest.mark.parametrize(
    "change",
    [
        lambda h: h.pop("X-Hub-Signature-256"),
        lambda h: h.update({"X-Hub-Signature-256": "sha256=" + "0" * 64}),
        lambda h: h.update({"X-Hub-Signature-256": h["X-Hub-Signature-256"][7:]}),
        lambda h: h.update({"X-Hub-Signature-256": "sha256=\xe9"}),
    ],
)
def test_bad_signature_is_refused_and_nothing_is_stored(client, change):
    headers = signed_headers(WEBHOOK_SECRET, "ping", b"{}", "d1")
    change(headers)
    headers = {k: v.encode("latin-1") for k, v in headers.items()}
    assert client.post("/api/webhooks/github", content=b"{}", headers=headers).status_code == 401
    assert count(WebhookEvent) == 0


def test_signature_covers_exact_bytes(client):
    headers = signed_headers(WEBHOOK_SECRET, "ping", b'{"a": 1}', "d1")
    response = client.post("/api/webhooks/github", content=b'{"a":1}', headers=headers)
    assert response.status_code == 401


def test_oversized_body_is_refused(client, settings):
    settings.webhook_max_bytes = 10
    body = b"x" * 11
    headers = signed_headers(WEBHOOK_SECRET, "ping", body, "d1")
    assert client.post("/api/webhooks/github", content=body, headers=headers).status_code == 413


def test_event_run_and_outbox_are_stored_together(world, repo):
    response = world.push(repo)
    assert response.status_code == 202 and response.json()["status"] == "queued"
    assert (count(WebhookEvent), count(ReviewRun), count(OutboxMessage)) == (1, 1, 1)


def test_repeated_delivery_id_is_ignored(world, repo):
    world.push(repo, delivery="same")
    assert world.push(repo, delivery="same").json() == {"status": "duplicate"}
    assert (count(WebhookEvent), count(ReviewRun), count(OutboxMessage)) == (1, 1, 1)


def test_concurrent_copies_of_one_delivery_create_one_run(repo, settings):
    body = json.dumps(pull_request_payload(repo, repo.pulls[1], "opened", 0, T0)).encode()
    results = []
    threads = [
        threading.Thread(
            target=lambda: results.append(ingest("same", "pull_request", body, settings)["status"])
        )
        for _ in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["duplicate"] * 5 + ["queued"]
    assert (count(ReviewRun), count(OutboxMessage)) == (1, 1)


def test_new_delivery_for_same_revision_does_not_review_twice(world, repo):
    world.push(repo)
    assert world.push(repo, action="reopened").json()["status"] == "already_reviewed"
    assert (count(WebhookEvent), count(ReviewRun)) == (2, 1)


@pytest.mark.parametrize("action", ["closed", "edited", "labeled"])
def test_other_actions_do_not_start_reviews(world, repo, action):
    assert world.push(repo, action=action).json()["status"] == "ignored_action"
    assert count(ReviewRun) == 0


def test_malformed_payload_is_refused_without_echoing_it(world):
    response = world.deliver("pull_request", {"action": "opened", "secret": "hunter2"})
    assert response.status_code == 400
    assert "hunter2" not in response.text
    assert count(WebhookEvent) == 0


def test_new_push_supersedes_waiting_run(world, repo):
    world.push(repo, 0)
    world.push(repo, 1, action="synchronize")
    old, new = world.runs()
    assert (old.status, new.status) == (RunStatus.SUPERSEDED, RunStatus.PENDING)
    assert old.finished_at is not None


def test_late_delivery_of_older_push_is_ignored(world, repo):
    world.push(repo, 1, minutes=5)
    response = world.push(repo, 0, action="synchronize", minutes=1)
    assert response.json()["status"] == "out_of_order"
    assert [r.status for r in world.runs()] == [RunStatus.PENDING]


def test_reopening_a_superseded_revision_reviews_it(world, repo):
    world.push(repo)
    repo.pulls[1].state = "closed"
    assert world.work() == ["superseded"]
    repo.pulls[1].state = "open"
    assert world.push(repo, action="reopened", minutes=9).json()["status"] == "requeued"
    assert world.work() == ["succeeded"]


def test_suspended_installation_gets_no_reviews(world, repo):
    world.install(repo)
    world.install(repo, action="suspend")
    assert world.push(repo).json()["status"] == "installation_inactive"
    world.install(repo, action="unsuspend")
    assert world.push(repo).json()["status"] == "queued"


# --- Outbox ----------------------------------------------------------------


def test_queue_outage_does_not_lose_work(world, repo):
    world.push(repo)

    def broken(_message):
        raise ConnectionError("redis://user:hunter2@broker is down")

    assert dispatch_once(broken) == 0
    with transaction() as session:
        message = session.scalars(select(OutboxMessage)).one()
        assert message.published_at is None and message.publish_attempts == 1
        assert "hunter2" not in message.last_error
        message.available_at = func.now()
    assert len(world.dispatch()) == 1
    assert world.dispatch() == []


def test_crash_after_publish_sends_again_but_work_happens_once(world, repo):
    world.push(repo)
    sent = []

    class Crash(BaseException):
        pass

    def publish_then_die(message):
        sent.append(message.run_id)
        raise Crash

    with pytest.raises(Crash):
        dispatch_once(publish_then_die)
    sent += world.dispatch()
    assert len(sent) == 2 and sent[0] == sent[1]
    assert [world.job().process(run_id) for run_id in sent] == ["succeeded", "skipped"]
    assert len(world.reviews()) == 1


def test_two_dispatchers_do_not_send_the_same_message(world, repo):
    world.push(repo)
    inner = []

    def publish(_message):
        inner.append(dispatch_once(lambda m: inner.append(m)))

    assert dispatch_once(publish) == 1
    assert inner == [0]


def test_correlation_id_reaches_the_queue(world, repo):
    delivery = str(uuid.uuid4())
    world.push(repo, delivery=delivery)
    seen = []
    dispatch_once(lambda m: seen.append(m.correlation_id))
    assert seen == [delivery]


def test_new_base_branch_starts_a_review(world, repo):
    world.push(repo)
    payload = pull_request_payload(repo, repo.pulls[1], "edited", 0, T0 + timedelta(minutes=5))
    payload["pull_request"]["base"]["sha"] = "b" * 40
    payload["changes"] = {"title": {"from": "Old"}}
    assert world.deliver("pull_request", payload).json()["status"] == "ignored_action"
    payload["changes"] = {"base": {"ref": {"from": "develop"}, "sha": {"from": repo.base.sha}}}
    assert world.deliver("pull_request", payload).json()["status"] == "queued"
    old, new = world.runs()
    assert (old.status, new.status) == (RunStatus.SUPERSEDED, RunStatus.PENDING)
    assert (new.base_sha, new.head_sha) == ("b" * 40, old.head_sha)
