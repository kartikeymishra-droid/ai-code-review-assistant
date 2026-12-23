"""GitHub webhook intake: verify, persist, queue, answer. No GitHub or model calls here."""

import hashlib
import hmac
import uuid
from datetime import datetime
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from reviewer import ANALYSIS_VERSION
from reviewer.config import Settings, get_settings
from reviewer.db import transaction
from reviewer.jobs.outbox import enqueue_run
from reviewer.models import (
    AuditLog,
    Installation,
    InstallationStatus,
    Repository,
    RepositoryGrant,
    ReviewRun,
    RunStatus,
    WebhookEvent,
    Workspace,
)
from reviewer.observability import get_logger

log = get_logger(__name__)
router = APIRouter()

REVIEWED_ACTIONS = {"opened", "reopened", "synchronize"}
_SHA = r"^[0-9a-f]{40}([0-9a-f]{24})?$"


def signature_is_valid(secret: str, body: bytes, header: str | None) -> bool:
    """GitHub's documented check: HMAC-SHA256 of the raw body, compared in constant time."""
    if not header or not header.startswith("sha256=") or not header.isascii():
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


# --- Payload shapes: only the fields we use --------------------------------


class _Account(BaseModel):
    id: int
    login: str
    type: str = "User"


class _Repo(BaseModel):
    id: int
    full_name: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    private: bool = True


class _RepoWithOwner(_Repo):
    owner: _Account


class _InstallationRef(BaseModel):
    id: int


class _InstallationFull(_InstallationRef):
    account: _Account


class _Commit(BaseModel):
    sha: str = Field(pattern=_SHA)


class _Pull(BaseModel):
    number: int
    title: str
    user: _Account | None = None
    updated_at: datetime
    head: _Commit
    base: _Commit


class PullRequestEvent(BaseModel):
    action: str
    pull_request: _Pull
    changes: dict[str, Any] = {}
    repository: _RepoWithOwner
    installation: _InstallationRef

    @property
    def needs_review(self) -> bool:
        """New commits, or a new base branch, which changes the diff. Title edits do not."""
        return self.action in REVIEWED_ACTIONS or (
            self.action == "edited" and "base" in self.changes
        )


class InstallationEvent(BaseModel):
    action: str
    installation: _InstallationFull
    repositories: list[_Repo] = []
    repositories_added: list[_Repo] = []
    repositories_removed: list[_InstallationRef] = []


# --- Persistence -----------------------------------------------------------


def _upsert_installation(
    session: Session, installation_id: int, account: _Account, is_demo: bool
) -> Installation:
    workspace_id = session.scalar(
        insert(Workspace)
        .values(
            github_account_id=account.id,
            login=account.login,
            account_type=account.type,
            is_demo=is_demo,
        )
        .on_conflict_do_update(
            index_elements=[Workspace.github_account_id], set_={"login": account.login}
        )
        .returning(Workspace.id)
    )
    session.execute(
        insert(Installation)
        .values(github_installation_id=installation_id, workspace_id=workspace_id)
        .on_conflict_do_nothing(index_elements=[Installation.github_installation_id])
    )
    return session.scalars(
        select(Installation).where(Installation.github_installation_id == installation_id)
    ).one()


def _upsert_repository(session: Session, installation: Installation, repo: _Repo) -> uuid.UUID:
    existing = session.scalar(
        select(Repository).where(Repository.github_repository_id == repo.id).with_for_update()
    )
    if existing is not None and existing.workspace_id != installation.workspace_id:
        # Transferred to another account: earlier viewers must be confirmed by GitHub again.
        session.execute(delete(RepositoryGrant).where(RepositoryGrant.repository_id == existing.id))
    values = {
        "installation_id": installation.id,
        "workspace_id": installation.workspace_id,
        "full_name": repo.full_name,
        "private": repo.private,
        "is_active": True,
    }
    repository_id: uuid.UUID | None = session.scalar(
        insert(Repository)
        .values(github_repository_id=repo.id, **values)
        .on_conflict_do_update(index_elements=[Repository.github_repository_id], set_=values)
        .returning(Repository.id)
    )
    assert repository_id is not None  # noqa: S101 - upsert always returns a row
    return repository_id


def _handle_pull_request(
    session: Session, event: PullRequestEvent, correlation_id: str, is_demo: bool
) -> tuple[str, uuid.UUID | None]:
    if not event.needs_review:
        return "ignored_action", None
    installation = _upsert_installation(
        session, event.installation.id, event.repository.owner, is_demo
    )
    if installation.status != InstallationStatus.ACTIVE:
        return "installation_inactive", None
    repository_id = _upsert_repository(session, installation, event.repository)
    pr = event.pull_request

    newer = session.scalar(
        select(func.count())
        .select_from(ReviewRun)
        .where(
            ReviewRun.repository_id == repository_id,
            ReviewRun.pr_number == pr.number,
            ReviewRun.pr_updated_at > pr.updated_at,
        )
    )
    if newer:
        # GitHub does not promise delivery order. A newer revision is already known.
        return "out_of_order", None

    run_id = session.scalar(
        insert(ReviewRun)
        .values(
            repository_id=repository_id,
            pr_number=pr.number,
            pr_title=pr.title[:500],
            pr_author=pr.user.login if pr.user else "ghost",
            pr_updated_at=pr.updated_at,
            base_sha=pr.base.sha,
            head_sha=pr.head.sha,
            analysis_version=ANALYSIS_VERSION,
            correlation_id=correlation_id,
        )
        .on_conflict_do_nothing(constraint="uq_review_runs_revision")
        .returning(ReviewRun.id)
    )
    if run_id is None:
        return _revive_or_ignore(session, repository_id, pr)
    # Strictly older only: with equal timestamps the order is unknown, and the worker
    # compares each run with the live pull request anyway.
    session.execute(
        update(ReviewRun)
        .where(
            ReviewRun.repository_id == repository_id,
            ReviewRun.pr_number == pr.number,
            ReviewRun.status.in_([RunStatus.PENDING, RunStatus.RUNNING]),
            ReviewRun.pr_updated_at < pr.updated_at,
            ReviewRun.id != run_id,
        )
        .values(
            status=RunStatus.SUPERSEDED,
            status_reason=f"Replaced by {pr.head.sha[:7]}",
            error_code=None,
            lease_token=None,
            lease_expires_at=None,
            next_attempt_at=None,
            finished_at=func.now(),
        )
    )
    enqueue_run(session, run_id, correlation_id)
    return "queued", run_id


def _revive_or_ignore(
    session: Session, repository_id: uuid.UUID, pr: _Pull
) -> tuple[str, uuid.UUID | None]:
    """The exact revision has a run. Redo it only if it was superseded and is current again,
    as after close-and-reopen or a force-push back to an earlier commit."""
    run = session.scalars(
        select(ReviewRun)
        .where(
            ReviewRun.repository_id == repository_id,
            ReviewRun.pr_number == pr.number,
            ReviewRun.base_sha == pr.base.sha,
            ReviewRun.head_sha == pr.head.sha,
            ReviewRun.analysis_version == ANALYSIS_VERSION,
        )
        .with_for_update()
    ).one()
    run.pr_updated_at = pr.updated_at
    if run.status != RunStatus.SUPERSEDED:
        return "already_reviewed", run.id
    run.status = RunStatus.PENDING
    run.status_reason = None
    run.finished_at = None
    run.attempt = 0
    enqueue_run(session, run.id, run.correlation_id)
    return "requeued", run.id


def _handle_installation(session: Session, event: InstallationEvent, is_demo: bool) -> str:
    installation = _upsert_installation(
        session, event.installation.id, event.installation.account, is_demo
    )
    status = {
        "created": InstallationStatus.ACTIVE,
        "unsuspend": InstallationStatus.ACTIVE,
        "suspend": InstallationStatus.SUSPENDED,
        "deleted": InstallationStatus.DELETED,
    }.get(event.action)
    if status is not None and installation.status != InstallationStatus.DELETED:
        installation.status = status
    if installation.status == InstallationStatus.DELETED:
        session.execute(
            update(Repository)
            .where(Repository.installation_id == installation.id)
            .values(is_active=False)
        )
    else:
        for repo in [*event.repositories, *event.repositories_added]:
            _upsert_repository(session, installation, repo)
    removed = [r.id for r in event.repositories_removed]
    if removed:
        session.execute(
            update(Repository)
            .where(
                Repository.github_repository_id.in_(removed),
                Repository.installation_id == installation.id,
            )
            .values(is_active=False)
        )
    session.add(
        AuditLog(
            workspace_id=installation.workspace_id,
            actor="github",
            action=f"installation.{event.action}",
            target_type="installation",
            target_id=str(event.installation.id),
            details={"added": len(event.repositories_added), "removed": len(removed)},
        )
    )
    return "installation_updated"


def ingest(delivery_id: str, event_type: str, body: bytes, settings: Settings) -> dict[str, Any]:
    """Event, run and outbox message are one transaction: all of them exist, or none."""
    pull: PullRequestEvent | None = None
    installation: InstallationEvent | None = None
    if event_type == "pull_request":
        pull = PullRequestEvent.model_validate_json(body)
    elif event_type in ("installation", "installation_repositories"):
        installation = InstallationEvent.model_validate_json(body)
    parsed = pull or installation

    summary: dict[str, Any] = {}
    if pull is not None:
        summary = {
            "pr_number": pull.pull_request.number,
            "base_sha": pull.pull_request.base.sha,
            "head_sha": pull.pull_request.head.sha,
        }
    with transaction() as session:
        event_id = session.scalar(
            insert(WebhookEvent)
            .values(
                delivery_id=delivery_id,
                event_type=event_type,
                action=parsed.action[:64] if parsed else None,
                github_installation_id=parsed.installation.id if parsed else None,
                github_repository_id=pull.repository.id if pull else None,
                summary=summary,
                body_sha256=hashlib.sha256(body).hexdigest(),
                outcome="received",
            )
            # A concurrent copy of this delivery waits here until the first one commits.
            .on_conflict_do_nothing(index_elements=[WebhookEvent.delivery_id])
            .returning(WebhookEvent.id)
        )
        if event_id is None:
            return {"status": "duplicate"}
        run_id: uuid.UUID | None = None
        if pull is not None:
            outcome, run_id = _handle_pull_request(session, pull, delivery_id, settings.is_fixture)
        elif installation is not None:
            outcome = _handle_installation(session, installation, settings.is_fixture)
        else:
            outcome = "ignored_event"
        session.execute(
            update(WebhookEvent)
            .where(WebhookEvent.id == event_id)
            .values(outcome=outcome, run_id=run_id)
        )
    return {"status": outcome, "run_id": str(run_id) if run_id else None}


async def _read_limited(request: Request, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/api/webhooks/github", status_code=202)
async def github_webhook(
    request: Request, response: Response, settings: Settings = Depends(get_settings)
) -> dict[str, Any]:
    body = await _read_limited(request, settings.webhook_max_bytes)
    if body is None:
        response.status_code = 413
        return {"error": "payload too large"}
    secret = settings.github_webhook_secret.get_secret_value()
    if not signature_is_valid(secret, body, request.headers.get("x-hub-signature-256")):
        log.warning("webhook_signature_invalid")
        response.status_code = 401
        return {"error": "invalid signature"}
    delivery_id = request.headers.get("x-github-delivery", "")
    event_type = request.headers.get("x-github-event", "")
    if not 0 < len(delivery_id) <= 128 or not 0 < len(event_type) <= 64:
        response.status_code = 400
        return {"error": "missing delivery headers"}
    structlog.contextvars.bind_contextvars(correlation_id=delivery_id)
    try:
        result = await run_in_threadpool(ingest, delivery_id, event_type, body, settings)
    except ValidationError as exc:
        # Field names only; values could be private.
        fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
        log.warning("webhook_payload_invalid", event_type=event_type, fields=fields[:20])
        response.status_code = 400
        return {"error": "unexpected payload"}
    log.info("webhook_received", event_type=event_type, outcome=result["status"])
    return result
