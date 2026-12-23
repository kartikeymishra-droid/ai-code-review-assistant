"""Dashboard API. Every query is limited by visible_repositories(); misses return 404."""

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.orm import Session, selectinload

from reviewer.api.auth import (
    CurrentUser,
    current_user,
    require_same_origin,
    visible_repositories,
)
from reviewer.config import Settings, get_settings
from reviewer.db import db_session
from reviewer.jobs.runs import retry_failed
from reviewer.models import (
    AuditLog,
    Feedback,
    Finding,
    FindingPlacement,
    Installation,
    LLMCall,
    Repository,
    RepositoryGrant,
    ReviewRun,
    RunStatus,
    Verdict,
    Workspace,
)

router = APIRouter(prefix="/api")

PAGE_SIZE = 25


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class WorkspaceOut(Out):
    login: str
    is_demo: bool


class MeOut(BaseModel):
    login: str
    is_demo: bool
    workspaces: list[WorkspaceOut]


class RepositoryOut(BaseModel):
    id: uuid.UUID
    full_name: str
    private: bool
    is_demo: bool
    can_write: bool
    installation_status: str  # active | suspended | deleted | removed
    runs_total: int
    last_run_at: datetime | None
    last_run_status: str | None


class FeedbackCounts(BaseModel):
    useful: int = 0
    false_positive: int = 0
    dismissed: int = 0


class RunSummary(BaseModel):
    id: uuid.UUID
    repository_id: uuid.UUID
    repository: str
    is_demo: bool
    pr_number: int
    pr_title: str
    pr_author: str
    head_sha: str
    status: RunStatus
    status_reason: str | None
    provider: str | None
    findings: int
    created_at: datetime
    finished_at: datetime | None


class RunPage(BaseModel):
    runs: list[RunSummary]
    next_cursor: uuid.UUID | None


class FindingOut(BaseModel):
    id: uuid.UUID
    source: str
    rule: str | None
    category: str
    severity: str
    path: str
    start_line: int
    end_line: int
    symbol: str | None
    title: str
    explanation: str
    trigger: str
    consequence: str
    evidence: str
    remediation: str
    placement: FindingPlacement
    placement_reason: str | None
    comment_url: str | None
    my_verdict: Verdict | None
    feedback: FeedbackCounts


class Usage(BaseModel):
    calls: int
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float | None  # None when any call has no known price
    models: list[str]


class RunDetail(RunSummary):
    base_sha: str
    pr_url: str
    can_retry: bool
    error_code: str | None
    attempt: int
    max_attempts: int
    next_attempt_at: datetime | None
    started_at: datetime | None
    analyzed_at: datetime | None
    analysis_version: str
    model: str | None
    prompt_version: str | None
    retrieval_config: dict[str, Any] | None
    coverage: dict[str, Any] | None
    rejected: dict[str, int] | None
    review_url: str | None
    publication: str | None
    usage: Usage
    items: list[FindingOut]


@router.get("/me")
def me(user: CurrentUser = Depends(current_user), session: Session = Depends(db_session)) -> MeOut:
    workspaces = session.scalars(
        select(Workspace)
        .where(
            Workspace.id.in_(
                select(Repository.workspace_id).where(Repository.id.in_(visible_repositories(user)))
            )
        )
        .order_by(Workspace.login)
    ).all()
    return MeOut(
        login=user.login,
        is_demo=user.is_demo,
        workspaces=[WorkspaceOut.model_validate(w) for w in workspaces],
    )


@router.get("/repositories")
def repositories(
    user: CurrentUser = Depends(current_user), session: Session = Depends(db_session)
) -> list[RepositoryOut]:
    totals = (
        select(ReviewRun.repository_id, func.count().label("total"))
        .group_by(ReviewRun.repository_id)
        .subquery()
    )
    latest = (
        select(ReviewRun.repository_id, ReviewRun.created_at, ReviewRun.status)
        .ext(distinct_on(ReviewRun.repository_id))
        .order_by(ReviewRun.repository_id, ReviewRun.created_at.desc())
        .subquery()
    )
    rows = session.execute(
        select(
            Repository, Installation.status, Workspace.is_demo, RepositoryGrant.can_write,
            func.coalesce(totals.c.total, 0), latest.c.created_at, latest.c.status,
        )
        .join(Installation, Installation.id == Repository.installation_id)
        .join(Workspace, Workspace.id == Repository.workspace_id)
        .join(
            RepositoryGrant,
            (RepositoryGrant.repository_id == Repository.id) & (RepositoryGrant.user_id == user.id),
        )
        .outerjoin(totals, totals.c.repository_id == Repository.id)
        .outerjoin(latest, latest.c.repository_id == Repository.id)
        .where(Repository.id.in_(visible_repositories(user)))
        .order_by(Repository.full_name)
    ).all()  # fmt: skip
    return [
        RepositoryOut(
            id=repo.id,
            full_name=repo.full_name,
            private=repo.private,
            is_demo=is_demo,
            can_write=can_write,
            installation_status=status.value if repo.is_active or status != "active" else "removed",
            runs_total=total,
            last_run_at=last_at,
            last_run_status=last_status,
        )
        for repo, status, is_demo, can_write, total, last_at, last_status in rows
    ]


def _summary(run: ReviewRun, is_demo: bool, findings: int) -> dict[str, Any]:
    return {
        "id": run.id,
        "repository_id": run.repository_id,
        "repository": run.repository.full_name,
        "is_demo": is_demo,
        "pr_number": run.pr_number,
        "pr_title": run.pr_title,
        "pr_author": run.pr_author,
        "head_sha": run.head_sha,
        "status": run.status,
        "status_reason": run.status_reason,
        "provider": run.provider,
        "findings": findings,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
    }


@router.get("/runs")
def list_runs(
    repository_id: uuid.UUID | None = None,
    status: RunStatus | None = None,
    before: uuid.UUID | None = Query(None, description="Cursor from a previous page"),
    user: CurrentUser = Depends(current_user),
    session: Session = Depends(db_session),
) -> RunPage:
    finding_count = (
        select(func.count()).where(Finding.run_id == ReviewRun.id).correlate(ReviewRun)
    ).scalar_subquery()
    query = (
        select(ReviewRun, Workspace.is_demo, finding_count)
        .join(Repository, Repository.id == ReviewRun.repository_id)
        .join(Workspace, Workspace.id == Repository.workspace_id)
        .where(ReviewRun.repository_id.in_(visible_repositories(user)))
        .options(selectinload(ReviewRun.repository))
        .order_by(ReviewRun.created_at.desc(), ReviewRun.id.desc())
        .limit(PAGE_SIZE + 1)
    )
    if repository_id is not None:
        query = query.where(ReviewRun.repository_id == repository_id)
    if status is not None:
        query = query.where(ReviewRun.status == status)
    if before is not None:
        cursor = _visible_run(session, user, before)
        query = query.where(
            tuple_(ReviewRun.created_at, ReviewRun.id) < tuple_(cursor.created_at, cursor.id)
        )
    rows = session.execute(query).all()
    page = rows[:PAGE_SIZE]
    return RunPage(
        runs=[RunSummary(**_summary(run, is_demo, n)) for run, is_demo, n in page],
        next_cursor=page[-1][0].id if len(rows) > PAGE_SIZE else None,
    )


def _visible_run(session: Session, user: CurrentUser, run_id: uuid.UUID) -> ReviewRun:
    run = session.scalar(
        select(ReviewRun).where(
            ReviewRun.id == run_id, ReviewRun.repository_id.in_(visible_repositories(user))
        )
    )
    if run is None:
        raise HTTPException(404, "Review not found")
    return run


def _can_write(session: Session, user: CurrentUser, repository_id: uuid.UUID) -> bool:
    grant = session.get(RepositoryGrant, (user.id, repository_id))
    return grant is not None and grant.can_write


@router.get("/runs/{run_id}")
def run_detail(
    run_id: uuid.UUID,
    user: CurrentUser = Depends(current_user),
    session: Session = Depends(db_session),
    settings: Settings = Depends(get_settings),
) -> RunDetail:
    run = _visible_run(session, user, run_id)
    is_demo = session.scalars(
        select(Workspace.is_demo).where(Workspace.id == run.repository.workspace_id)
    ).one()
    calls: list[LLMCall] = list(run.llm_calls)
    costs = [c.estimated_cost_usd for c in calls]
    pr_url = f"{settings.github_web_url}/{run.repository.full_name}/pull/{run.pr_number}"
    counts: dict[uuid.UUID, FeedbackCounts] = {}
    mine: dict[uuid.UUID, Verdict] = {}
    for fb in session.scalars(
        select(Feedback)
        .join(Finding, Finding.id == Feedback.finding_id)
        .where(Finding.run_id == run.id)
    ):
        entry = counts.setdefault(fb.finding_id, FeedbackCounts())
        setattr(entry, fb.verdict.value, getattr(entry, fb.verdict.value) + 1)
        if fb.user_id == user.id:
            mine[fb.finding_id] = fb.verdict
    return RunDetail(
        **_summary(run, is_demo, len(run.findings)),
        base_sha=run.base_sha,
        pr_url=pr_url,
        can_retry=run.status == RunStatus.FAILED and _can_write(session, user, run.repository_id),
        error_code=run.error_code,
        attempt=run.attempt,
        max_attempts=settings.max_attempts,
        next_attempt_at=run.next_attempt_at,
        started_at=run.started_at,
        analyzed_at=run.analyzed_at,
        analysis_version=run.analysis_version,
        model=run.model,
        prompt_version=run.prompt_version,
        retrieval_config=run.retrieval_config,
        coverage=run.coverage,
        rejected=run.rejected,
        review_url=run.publication.html_url if run.publication else None,
        publication=run.publication.status.value if run.publication else None,
        usage=Usage(
            calls=len(calls),
            input_tokens=sum(c.input_tokens for c in calls),
            output_tokens=sum(c.output_tokens for c in calls),
            estimated_cost_usd=float(sum(c for c in costs if c is not None))
            if costs and None not in costs
            else None,
            models=sorted({c.model for c in calls}),
        ),
        items=[
            FindingOut(
                **{
                    name: getattr(f, name)
                    for name in (
                        "id", "source", "rule", "category", "severity", "path", "start_line",
                        "end_line", "symbol", "title", "explanation", "trigger", "consequence",
                        "evidence", "remediation", "placement", "placement_reason",
                    )
                },
                comment_url=f"{pr_url}#discussion_r{f.github_comment_id}"
                if f.github_comment_id
                else None,
                my_verdict=mine.get(f.id),
                feedback=counts.get(f.id, FeedbackCounts()),
            )
            for f in run.findings
        ],
    )  # fmt: skip


@router.post("/runs/{run_id}/retry", status_code=202, dependencies=[Depends(require_same_origin)])
def retry_run(
    run_id: uuid.UUID,
    user: CurrentUser = Depends(current_user),
    session: Session = Depends(db_session),
) -> dict[str, Literal["queued"]]:
    run = _visible_run(session, user, run_id)
    if not _can_write(session, user, run.repository_id):
        raise HTTPException(403, "Retrying needs write access to the repository")
    if not retry_failed(session, run, user.login, user.id):
        raise HTTPException(409, "Only failed reviews can be retried")
    return {"status": "queued"}


class FeedbackIn(BaseModel):
    verdict: Verdict | None  # None clears an earlier answer


@router.put("/findings/{finding_id}/feedback", dependencies=[Depends(require_same_origin)])
def set_feedback(
    finding_id: uuid.UUID,
    body: FeedbackIn,
    user: CurrentUser = Depends(current_user),
    session: Session = Depends(db_session),
) -> dict[str, Verdict | None]:
    workspace_id = session.scalar(
        select(Repository.workspace_id)
        .join(ReviewRun, ReviewRun.repository_id == Repository.id)
        .join(Finding, Finding.run_id == ReviewRun.id)
        .where(Finding.id == finding_id, Repository.id.in_(visible_repositories(user)))
    )
    if workspace_id is None:
        raise HTTPException(404, "Finding not found")
    if body.verdict is None:
        existing = session.scalar(
            select(Feedback).where(Feedback.finding_id == finding_id, Feedback.user_id == user.id)
        )
        if existing is not None:
            session.delete(existing)
    else:
        session.execute(
            insert(Feedback)
            .values(finding_id=finding_id, user_id=user.id, verdict=body.verdict)
            .on_conflict_do_update(
                index_elements=[Feedback.finding_id, Feedback.user_id],
                set_={"verdict": body.verdict, "updated_at": func.now()},
            )
        )
    session.add(
        AuditLog(
            workspace_id=workspace_id, actor_user_id=user.id, actor=user.login,
            action="finding.feedback", target_type="finding", target_id=str(finding_id),
            details={"verdict": body.verdict},
        )
    )  # fmt: skip
    return {"verdict": body.verdict}
