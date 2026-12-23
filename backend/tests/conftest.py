"""Tests run on real PostgreSQL (docker-compose.test.yml) and reach the fake GitHub over HTTP."""

import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).parent.parent
ORIGIN = "http://localhost:3000"
WEBHOOK_SECRET = "test-webhook-secret-value"
SERVER = os.environ.get(
    "TEST_DATABASE_SERVER", "postgresql+psycopg://reviewer:reviewer@127.0.0.1:55432"
)
DATABASE = "reviewer_test_" + os.environ.get("PYTEST_XDIST_WORKER", "main")

os.environ.update(
    {
        "ENVIRONMENT": "development",
        "DATABASE_URL": f"{SERVER}/{DATABASE}",
        "REDIS_URL": "redis://127.0.0.1:1/0",  # nothing listens here; tests inject the queue
        "SESSION_SECRET": "x" * 40,
        "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "GITHUB_MODE": "fixture",
        "GITHUB_APP_SLUG": "review-bot",
        "DEMO_LOGIN_ENABLED": "true",
        "PUBLIC_URL": ORIGIN,
        "LLM_PROVIDER": "mock",
        "RETRY_BASE_SECONDS": "0.01",
        "RETRY_MAX_SECONDS": "0.02",
    }
)

import pytest  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, select, text  # noqa: E402

from reviewer.config import Settings, get_settings  # noqa: E402
from reviewer.db import get_engine, transaction  # noqa: E402
from reviewer.demo import (  # noqa: E402
    installation_payload,
    pull_request_payload,
    signed_headers,
)
from reviewer.github.fake_server import FakeGitHub, FakePull, FakeRepo, create_app  # noqa: E402
from reviewer.github.local_repo import Snapshot  # noqa: E402
from reviewer.jobs.outbox import dispatch_once  # noqa: E402
from reviewer.jobs.pipeline import Job  # noqa: E402
from reviewer.llm.base import LLMRequest, LLMResponse  # noqa: E402
from reviewer.llm.mock import MockProvider  # noqa: E402
from reviewer.models import Base, ReviewRun  # noqa: E402

BUGGY = """\
import sqlite3


def find_user(conn, name):
    return conn.execute(f"SELECT * FROM users WHERE name = '{name}'")


def average(values):
    return sum(values) / len(values)
"""
CLEAN_BASE = """\
import sqlite3


def find_user(conn, name):
    return conn.execute("SELECT * FROM users WHERE name = ?", (name,))
"""


@pytest.fixture(scope="session", autouse=True)
def _schema() -> None:
    admin = create_engine(f"{SERVER}/postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {DATABASE}"))
    admin.dispose()
    command.upgrade(AlembicConfig(str(BACKEND / "alembic.ini")), "head")


@pytest.fixture(autouse=True)
def _clean_tables(_schema: None) -> None:
    names = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with get_engine().begin() as connection:
        connection.execute(text(f"TRUNCATE {names} CASCADE"))


class _Swappable:
    """One HTTP server per session, with a fresh fake GitHub behind it for each test."""

    app: Any = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.app(scope, receive, send)


@pytest.fixture(scope="session")
def _github_server() -> Iterator[tuple[str, _Swappable]]:
    holder = _Swappable()
    server = uvicorn.Server(
        uvicorn.Config(holder, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", holder
    server.should_exit = True
    thread.join(5)


def make_repo(name: str = "shop", repo_id: int = 1, installation_id: int = 10,
              owner: str = "octo", owner_id: int = 100) -> FakeRepo:  # fmt: skip
    base = Snapshot({"app/users.py": CLEAN_BASE.encode()})
    repo = FakeRepo(repo_id, installation_id, owner, owner_id, name, True, base)
    versions = [
        Snapshot({"app/users.py": BUGGY.encode()}),
        Snapshot({"app/users.py": ("# moved\n" + BUGGY).encode()}),
    ]
    repo.pulls[1] = FakePull(1, "Add search", "Body", "dev", versions)
    return repo


@pytest.fixture
def github(_github_server: tuple[str, _Swappable]) -> FakeGitHub:
    fake = FakeGitHub("review-bot")
    repo = make_repo()
    fake.repos[repo.full_name] = repo
    _github_server[1].app = create_app(fake)
    return fake


@pytest.fixture
def repo(github: FakeGitHub) -> FakeRepo:
    return github.repos["octo/shop"]


@pytest.fixture
def settings(_github_server: tuple[str, _Swappable]) -> Settings:
    # githubkit caches installation tokens per App ID for the whole process.
    app_id = str(uuid.uuid4().int % 10**9)
    url = _github_server[0]
    return Settings(github_api_url=url, github_web_url=url, github_app_id=app_id)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    from reviewer.api.app import create_app as create_api

    app = create_api()
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app, headers={"Origin": ORIGIN}) as test_client:
        yield test_client


class ScriptedProvider:
    """Returns prepared responses in order, repeating the last. Exceptions are raised."""

    name = "scripted"
    model = "scripted-1"

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step = step()
        if isinstance(step, LLMResponse):
            return step
        body = step if isinstance(step, str) else json.dumps(step)
        return LLMResponse(body, "end_turn", self.model, 100, 20, None, 5)


T0 = datetime(2026, 1, 1, tzinfo=UTC)


class World:
    """Drives the system the way GitHub, the dispatcher and a worker would."""

    def __init__(self, client: TestClient, settings: Settings, github: FakeGitHub) -> None:
        self.client, self.settings, self.github = client, settings, github
        self.queue: list[uuid.UUID] = []

    def deliver(self, event: str, payload: Any, delivery: str | None = None) -> Any:
        body = json.dumps(payload).encode()
        headers = signed_headers(WEBHOOK_SECRET, event, body, delivery or str(uuid.uuid4()))
        return self.client.post("/api/webhooks/github", content=body, headers=headers)

    def push(self, repo: FakeRepo, version: int = 0, *, number: int = 1, action: str = "opened",
             minutes: int | None = None, delivery: str | None = None) -> Any:  # fmt: skip
        """Move the PR head to a version and send the matching webhook."""
        pull = repo.pulls[number]
        pull.current = version
        when = T0 + timedelta(minutes=version if minutes is None else minutes)
        return self.deliver(
            "pull_request", pull_request_payload(repo, pull, action, version, when), delivery
        )

    def install(self, *repos: FakeRepo, action: str = "created") -> Any:
        return self.deliver("installation", installation_payload(list(repos), action))

    def dispatch(self) -> list[uuid.UUID]:
        batch: list[uuid.UUID] = []
        dispatch_once(lambda message: batch.append(message.run_id))
        self.queue += batch
        return batch

    def job(self, provider: Any = None, **changes: Any) -> Job:
        return Job(self.settings.model_copy(update=changes), provider or MockProvider())

    def work(self, provider: Any = None, **changes: Any) -> list[str]:
        """Dispatch and run jobs until the outbox stays empty."""
        outcomes: list[str] = []
        for _ in range(20):
            time.sleep(0.03)  # let the millisecond-scale test backoff pass
            batch = self.dispatch()
            if not batch:
                break
            outcomes += [self.job(provider, **changes).process(run_id) for run_id in batch]
        return outcomes

    def runs(self) -> list[ReviewRun]:
        with transaction() as session:
            found = list(session.scalars(select(ReviewRun).order_by(ReviewRun.pr_updated_at)))
            for run in found:
                _ = run.findings, run.publication, run.llm_calls
            return found

    def reviews(self, repo: str = "octo/shop", number: int = 1) -> list[dict[str, Any]]:
        return self.github.reviews.get((repo, number), [])


@pytest.fixture
def world(client: TestClient, settings: Settings, github: FakeGitHub) -> World:
    return World(client, settings, github)
