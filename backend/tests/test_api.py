import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from reviewer.api.auth import replace_grants
from reviewer.config import Settings, get_settings
from reviewer.db import transaction
from reviewer.github.client import AccessibleRepository, user_access
from reviewer.github.fake_server import Fault
from reviewer.models import (
    AuditLog,
    Feedback,
    Installation,
    Repository,
    RepositoryGrant,
    RunStatus,
    User,
    Workspace,
)

from .conftest import ORIGIN, make_repo


@pytest.fixture
def tenants(world, github):
    """Two workspaces with one finished review each; demo-alice sees acme, demo-bob globex."""
    repos = {}
    for i, owner in enumerate(("acme-demo", "globex-demo")):
        repo = make_repo("app", 50 + i, 70 + i, owner, 900 + i)
        github.repos[repo.full_name] = repos[owner] = repo
        world.install(repo)
        world.push(repo)
    world.work()
    return repos


def sign_in(client: TestClient, login: str) -> TestClient:
    response = client.post("/api/auth/demo", json={"login": login})
    assert response.status_code == 200
    return client


@pytest.fixture
def alice(client, tenants):
    return sign_in(client, "demo-alice")


@pytest.fixture
def bob(client, tenants):
    other = TestClient(client.app, headers={"Origin": ORIGIN})
    return sign_in(other, "demo-bob")


def only_run(client):
    (run,) = client.get("/api/runs").json()["runs"]
    return client.get(f"/api/runs/{run['id']}").json()


NOBODY = uuid.UUID(int=1)


# --- Isolation -------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/me"),
        ("GET", "/api/repositories"),
        ("GET", "/api/runs"),
        ("GET", f"/api/runs/{NOBODY}"),
        ("POST", f"/api/runs/{NOBODY}/retry"),
        ("PUT", f"/api/findings/{NOBODY}/feedback"),
    ],
)
def test_everything_needs_a_session(client, method, path):
    response = client.request(method, path, json={"verdict": None})
    assert response.status_code == 401


def test_each_user_sees_only_their_workspace(alice, bob):
    for client, owner in ((alice, "acme-demo"), (bob, "globex-demo")):
        assert [w["login"] for w in client.get("/api/me").json()["workspaces"]] == [owner]
        assert [r["full_name"] for r in client.get("/api/repositories").json()] == [f"{owner}/app"]
        assert [r["repository"] for r in client.get("/api/runs").json()["runs"]] == [f"{owner}/app"]


def test_ids_from_another_workspace_give_no_access(alice, bob):
    target = only_run(bob)
    finding = target["items"][0]["id"]
    assert alice.get(f"/api/runs/{target['id']}").status_code == 404
    assert alice.post(f"/api/runs/{target['id']}/retry").status_code == 404
    assert alice.get("/api/runs", params={"before": target["id"]}).status_code == 404
    listing = alice.get("/api/runs", params={"repository_id": target["repository_id"]})
    assert listing.json()["runs"] == []
    response = alice.put(f"/api/findings/{finding}/feedback", json={"verdict": "useful"})
    assert response.status_code == 404
    with transaction() as session:
        assert session.scalars(select(Feedback)).all() == []


def test_membership_without_repository_grant_is_not_enough(alice):
    with transaction() as session:
        session.execute(RepositoryGrant.__table__.delete())
    assert alice.get("/api/repositories").json() == []
    assert alice.get("/api/runs").json()["runs"] == []


def test_transferred_repository_needs_fresh_grants(alice, bob, world, tenants, github):
    moved = tenants["acme-demo"]
    moved.owner, moved.owner_id, moved.installation_id = "globex-demo", 901, 71
    world.push(moved, action="reopened")
    assert alice.get("/api/runs").json()["runs"] == []
    assert len(bob.get("/api/runs").json()["runs"]) == 1  # not granted until next sign-in


def test_grants_follow_github_exactly(client, tenants):
    with transaction() as session:
        user = User(github_user_id=5, login="real")
        session.add(user)
        session.flush()
        ids = {r.github_repository_id for r in session.scalars(select(Repository))}
        assert ids == {50, 51}
        replace_grants(session, user.id, {70: [AccessibleRepository(50, False)], 999: []})
        session.flush()
        grants = session.scalars(select(RepositoryGrant)).all()
        assert [(g.can_write) for g in grants] == [False]
        # Repository 51 belongs to installation 71, so claiming it through 70 gives nothing.
        replace_grants(session, user.id, {70: [AccessibleRepository(51, True)]})
        session.flush()
        assert session.scalars(select(RepositoryGrant)).all() == []


def test_user_access_reads_every_page(settings, _github_server):
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/user/installations")
    def installations(page: int, per_page: int):
        return {"installations": [{"id": 7}] if page == 1 else []}

    @app.get("/user/installations/7/repositories")
    def repositories(page: int, per_page: int):
        ids = range(150)[(page - 1) * per_page : page * per_page]
        return {"repositories": [{"id": i, "permissions": {"push": i == 149}} for i in ids]}

    _github_server[1].app = app
    access = user_access(settings, "gho_user")
    assert len(access[7]) == 150 and access[7][-1].can_write and not access[7][0].can_write


# --- Demo login ------------------------------------------------------------


def test_demo_login_is_off_by_default_and_refused_in_production():
    assert Settings.model_fields["demo_login_enabled"].default is False
    assert Settings.model_fields["environment"].default == "production"
    with pytest.raises(ValueError, match="DEMO_LOGIN_ENABLED requires ENVIRONMENT=development"):
        Settings(environment="production", demo_login_enabled=True)


def test_demo_session_dies_when_demo_login_is_turned_off(alice, settings):
    off = settings.model_copy(update={"demo_login_enabled": False})
    alice.app.dependency_overrides[get_settings] = lambda: off
    assert alice.get("/api/me").status_code == 401
    assert alice.post("/api/auth/demo", json={"login": "demo-alice"}).status_code == 404


def test_cross_origin_writes_are_refused(alice):
    run = only_run(alice)
    url = f"/api/findings/{run['items'][0]['id']}/feedback"
    for origin in ("https://evil.example", "null", "http://localhost:3000.evil.example"):
        response = alice.put(url, json={"verdict": "useful"}, headers={"Origin": origin})
        assert response.status_code == 403


def test_github_sign_in_uses_state_and_pkce(client, settings):
    real = settings.model_copy(update={"github_mode": "github", "github_client_id": "Iv1.x"})
    client.app.dependency_overrides[get_settings] = lambda: real
    response = client.get("/api/auth/github/login", follow_redirects=False)
    assert response.status_code == 302
    location = response.headers["location"]
    assert "state=" in location and "code_challenge=" in location
    assert "code_challenge_method=S256" in location
    # A callback with a state we never issued must not sign anyone in.
    response = client.get("/api/auth/github/callback?code=x&state=forged", follow_redirects=False)
    assert response.headers["location"].endswith("/login?error=github")
    assert client.get("/api/me").status_code == 401


# --- Dashboard behaviour ---------------------------------------------------


def test_run_detail_has_the_metadata_the_dashboard_shows(alice):
    run = only_run(alice)
    assert run["status"] == "succeeded" and run["is_demo"] and run["provider"] == "mock"
    assert run["coverage"]["counts"] == {"reviewed": 1}
    assert run["usage"]["calls"] == 1 and run["usage"]["estimated_cost_usd"] is None
    assert run["analysis_version"] and run["prompt_version"] and run["retrieval_config"]
    assert run["items"][0]["comment_url"].startswith(run["pr_url"])


def test_feedback_can_be_set_changed_and_cleared(alice):
    finding = only_run(alice)["items"][0]["id"]
    url = f"/api/findings/{finding}/feedback"
    for verdict in ("useful", "false_positive", "dismissed", "dismissed"):
        assert alice.put(url, json={"verdict": verdict}).json() == {"verdict": verdict}
        item = only_run(alice)["items"][0]
        assert item["my_verdict"] == verdict and sum(item["feedback"].values()) == 1
    alice.put(url, json={"verdict": None})
    assert only_run(alice)["items"][0]["my_verdict"] is None
    assert alice.put(url, json={"verdict": "great"}).status_code == 422
    with transaction() as session:
        actions = session.scalars(select(AuditLog.action)).all()
    assert actions.count("finding.feedback") == 5


def test_failed_run_can_be_retried_once_by_a_writer(alice, world, tenants, github):
    repo = tenants["acme-demo"]
    github.faults.append(Fault("compare", 404))
    world.push(repo, 1, action="synchronize")
    assert world.work() == ["failed"]
    (failed,) = alice.get("/api/runs", params={"status": "failed"}).json()["runs"]
    url = f"/api/runs/{failed['id']}"
    assert alice.get(url).json()["can_retry"]

    with transaction() as session:
        session.execute(update(RepositoryGrant).values(can_write=False))
    assert not alice.get(url).json()["can_retry"]
    assert alice.post(f"{url}/retry").status_code == 403
    with transaction() as session:
        session.execute(update(RepositoryGrant).values(can_write=True))

    assert alice.post(f"{url}/retry").status_code == 202
    assert alice.post(f"{url}/retry").status_code == 409
    assert world.work() == ["succeeded"]
    assert alice.get(url).json()["status"] == RunStatus.SUCCEEDED


def test_run_history_pages_without_gaps(alice, world, tenants, monkeypatch):
    from reviewer.api import dashboard

    monkeypatch.setattr(dashboard, "PAGE_SIZE", 2)
    repo = tenants["acme-demo"]
    for n in range(2, 6):
        repo.pulls[n] = type(repo.pulls[1])(n, f"PR {n}", "", "dev", repo.pulls[1].versions)
        world.push(repo, number=n)
    seen, cursor = [], None
    while True:
        page = alice.get("/api/runs", params={"before": cursor} if cursor else {}).json()
        seen += [r["pr_number"] for r in page["runs"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == [1, 2, 3, 4, 5] and len(seen) == 5


def test_installation_status_is_visible(alice, world, tenants):
    world.install(tenants["acme-demo"], action="deleted")
    assert alice.get("/api/repositories").json()[0]["installation_status"] == "deleted"


# --- Operations ------------------------------------------------------------


def test_health_ready_and_metrics(client, world, tenants, settings):
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    # No Redis in tests: webhooks can still be stored, so the API stays ready and says so.
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"database": "ok", "queue": "unavailable"}
    text = client.get("/metrics").text
    assert 'reviewer_runs{status="succeeded"} 2.0' in text
    assert "reviewer_outbox_unpublished 0.0" in text
    assert 'reviewer_webhook_events{outcome="queued"} 2.0' in text

    locked = Settings(metrics_token="abc")
    client.app.dependency_overrides[get_settings] = lambda: locked
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer abc"}).status_code == 200


def test_production_settings_refuse_weak_configuration(monkeypatch):
    with pytest.raises(ValueError) as error:
        Settings(
            environment="production", session_secret="short", github_mode="github",
            demo_login_enabled=False,
        )  # fmt: skip
    for name in ("SESSION_SECRET", "GITHUB_APP_ID", "GITHUB_PRIVATE_KEY", "https", "METRICS_TOKEN"):
        assert name in str(error.value)


def test_database_refuses_repository_in_foreign_workspace(tenants):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError), transaction() as session:
        other = session.scalars(select(Workspace).where(Workspace.login == "globex-demo")).one()
        inst = session.scalars(
            select(Installation).where(Installation.github_installation_id == 70)
        ).one()
        session.add(
            Repository(
                github_repository_id=1234, installation_id=inst.id, workspace_id=other.id,
                full_name="x/y",
            )
        )  # fmt: skip


def test_cli_lists_and_retries(world, tenants, github, capsys):
    from reviewer.cli import main

    github.faults.append(Fault("compare", 404))
    world.push(tenants["acme-demo"], 1, action="synchronize")
    world.work()
    assert main(["runs", "--status", "failed"]) == 0
    run_id = capsys.readouterr().out.split("  ")[0].splitlines()[-1]
    assert main(["show", run_id]) == 0
    assert "github_not_found" in capsys.readouterr().out
    assert main(["retry", run_id]) == 0
    assert main(["retry", run_id]) == 1
    assert world.work() == ["succeeded"]


def test_github_sign_in_end_to_end_copies_access(client, tenants, settings, _github_server):
    """Against a stub of GitHub's OAuth and user endpoints, over HTTP."""
    from urllib.parse import parse_qs, urlsplit

    from fastapi import FastAPI, Request

    stub = FastAPI()
    seen = {}

    @stub.post("/login/oauth/access_token")
    async def token(request: Request):
        seen.update({k: v[0] for k, v in parse_qs((await request.body()).decode()).items()})
        return {"access_token": "gho_user", "token_type": "bearer", "scope": ""}

    @stub.get("/user")
    def user(request: Request):
        assert request.headers["authorization"] == "Bearer gho_user"
        return {"id": 77, "login": "dana"}

    @stub.get("/user/installations")
    def installations():
        return {"installations": [{"id": 70}]}

    @stub.get("/user/installations/70/repositories")
    def repositories():
        return {"repositories": [{"id": 50, "permissions": {"push": False}}]}

    _github_server[1].app = stub
    real = settings.model_copy(update={"github_mode": "github", "github_client_id": "Iv1.x"})
    client.app.dependency_overrides[get_settings] = lambda: real
    login = client.get("/api/auth/github/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    done = client.get(f"/api/auth/github/callback?code=c0de&state={state}", follow_redirects=False)
    assert (done.status_code, done.headers["location"]) == (303, ORIGIN)
    assert seen["code"] == "c0de" and seen["code_verifier"]

    assert client.get("/api/me").json()["login"] == "dana"
    (repo,) = client.get("/api/repositories").json()
    assert (repo["full_name"], repo["can_write"]) == ("acme-demo/app", False)
    assert "gho_user" not in str(client.cookies)


@pytest.mark.parametrize("broken", ["token", "user"])
def test_github_outage_during_sign_in_returns_to_the_login_page(
    client, settings, _github_server, broken
):
    from urllib.parse import parse_qs, urlsplit

    from fastapi import FastAPI, Response

    stub = FastAPI()

    @stub.post("/login/oauth/access_token")
    def token():
        if broken == "token":
            return Response("down", status_code=502)
        return {"access_token": "gho_user", "token_type": "bearer", "scope": ""}

    @stub.get("/user")
    def user():
        return Response("down", status_code=502)

    _github_server[1].app = stub
    real = settings.model_copy(update={"github_mode": "github", "github_client_id": "Iv1.x"})
    client.app.dependency_overrides[get_settings] = lambda: real
    login = client.get("/api/auth/github/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    done = client.get(f"/api/auth/github/callback?code=c0de&state={state}", follow_redirects=False)
    assert (done.status_code, done.headers["location"]) == (303, f"{ORIGIN}/login?error=github")
    assert client.get("/api/me").status_code == 401


def test_configuration_errors_do_not_print_secrets():
    with pytest.raises(ValueError) as error:
        Settings(session_secret="hunter2", environment="production")
    assert "SESSION_SECRET" in str(error.value) and "hunter2" not in str(error.value)
