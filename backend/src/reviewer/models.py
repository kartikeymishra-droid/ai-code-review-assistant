"""Database schema. Migrations in backend/migrations are the source of truth at runtime."""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {  # noqa: RUF012
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        str: Text,
    }


def _enum(cls: type[enum.StrEnum], name: str) -> Enum:
    return Enum(
        cls, name=name, native_enum=False, length=32,
        create_constraint=True, values_callable=lambda e: [m.value for m in e],
    )  # fmt: skip


class RunStatus(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class PublicationStatus(enum.StrEnum):
    SENDING = "sending"  # a request may have reached GitHub; reconcile before sending again
    PUBLISHED = "published"
    NOTHING_TO_PUBLISH = "nothing_to_publish"


class FindingPlacement(enum.StrEnum):
    PENDING = "pending"
    INLINE = "inline"
    SUMMARY = "summary"
    PREVIOUSLY_REPORTED = "previously_reported"
    OVER_LIMIT = "over_limit"


class Category(enum.StrEnum):
    CORRECTNESS = "correctness"
    SECURITY = "security"


class Severity(enum.StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Verdict(enum.StrEnum):
    USEFUL = "useful"
    FALSE_POSITIVE = "false_positive"
    DISMISSED = "dismissed"


class InstallationStatus(enum.StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class IdMixin:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class CreatedMixin:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class User(IdMixin, CreatedMixin, Base):
    __tablename__ = "users"
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    login: Mapped[str]
    is_demo: Mapped[bool] = mapped_column(server_default=text("false"))
    __table_args__ = (
        CheckConstraint("is_demo OR github_user_id IS NOT NULL", name="identity"),
        Index("uq_users_demo_login", "login", unique=True, postgresql_where=text("is_demo")),
    )


class Workspace(IdMixin, CreatedMixin, Base):
    """One workspace per GitHub account (user or organization)."""

    __tablename__ = "workspaces"
    github_account_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    login: Mapped[str]
    account_type: Mapped[str] = mapped_column(String(32))
    is_demo: Mapped[bool] = mapped_column(server_default=text("false"))


class Membership(CreatedMixin, Base):
    __tablename__ = "memberships"
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class Installation(IdMixin, CreatedMixin, Base):
    __tablename__ = "installations"
    github_installation_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), index=True)
    status: Mapped[InstallationStatus] = mapped_column(
        _enum(InstallationStatus, "installation_status"), default=InstallationStatus.ACTIVE
    )
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("id", "workspace_id"),)


class Repository(IdMixin, CreatedMixin, Base):
    __tablename__ = "repositories"
    github_repository_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    installation_id: Mapped[uuid.UUID] = mapped_column(index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(index=True)
    full_name: Mapped[str]
    private: Mapped[bool] = mapped_column(server_default=text("true"))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))

    installation: Mapped[Installation] = relationship(viewonly=True)
    workspace: Mapped[Workspace] = relationship(
        viewonly=True, primaryjoin="foreign(Repository.workspace_id) == Workspace.id"
    )
    __table_args__ = (
        # A repository can only sit in the workspace its installation belongs to.
        ForeignKeyConstraint(
            ["installation_id", "workspace_id"], ["installations.id", "installations.workspace_id"]
        ),
    )


class RepositoryGrant(Base):
    """What GitHub said this user may see, copied at login."""

    __tablename__ = "repository_grants"
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    can_write: Mapped[bool] = mapped_column(server_default=text("false"))
    synced_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ReviewRun(IdMixin, CreatedMixin, Base):
    __tablename__ = "review_runs"
    repository_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repositories.id"))
    pr_number: Mapped[int]
    pr_title: Mapped[str]
    pr_author: Mapped[str]
    pr_updated_at: Mapped[datetime]
    base_sha: Mapped[str] = mapped_column(String(64))
    head_sha: Mapped[str] = mapped_column(String(64))
    analysis_version: Mapped[str] = mapped_column(String(64))
    correlation_id: Mapped[str] = mapped_column(String(128))

    status: Mapped[RunStatus] = mapped_column(
        _enum(RunStatus, "run_status"), default=RunStatus.PENDING
    )
    status_reason: Mapped[str | None]
    error_code: Mapped[str | None] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(server_default=text("0"))
    lease_token: Mapped[uuid.UUID | None]
    lease_expires_at: Mapped[datetime | None]
    next_attempt_at: Mapped[datetime | None]

    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    retrieval_config: Mapped[dict[str, Any] | None]
    coverage: Mapped[dict[str, Any] | None]
    rejected: Mapped[dict[str, Any] | None]

    started_at: Mapped[datetime | None]
    analyzed_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    repository: Mapped[Repository] = relationship()
    findings: Mapped[list["Finding"]] = relationship(
        back_populates="run", order_by="Finding.position"
    )
    publication: Mapped["Publication | None"] = relationship(back_populates="run")
    llm_calls: Mapped[list["LLMCall"]] = relationship(order_by="LLMCall.created_at")

    __table_args__ = (
        UniqueConstraint(
            "repository_id",
            "pr_number",
            "base_sha",
            "head_sha",
            "analysis_version",
            name="uq_review_runs_revision",
        ),
        CheckConstraint(
            "(status = 'running') = (lease_token IS NOT NULL)", name="lease_iff_running"
        ),
        CheckConstraint(
            "(status IN ('succeeded','failed','superseded')) = (finished_at IS NOT NULL)",
            name="finished_iff_terminal",
        ),
        Index("ix_review_runs_repo_created", "repository_id", "created_at"),
        Index(
            "ix_review_runs_active",
            "status",
            "lease_expires_at",
            postgresql_where=text("status IN ('pending','running')"),
        ),
    )


class WebhookEvent(IdMixin, Base):
    """A delivery, reduced to the fields we use. The body hash allows later comparison."""

    __tablename__ = "webhook_events"
    delivery_id: Mapped[str] = mapped_column(String(128), unique=True)
    event_type: Mapped[str] = mapped_column(String(64))
    action: Mapped[str | None] = mapped_column(String(64))
    github_installation_id: Mapped[int | None] = mapped_column(BigInteger)
    github_repository_id: Mapped[int | None] = mapped_column(BigInteger)
    summary: Mapped[dict[str, Any]]
    body_sha256: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("review_runs.id"))
    received_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)


class OutboxMessage(IdMixin, CreatedMixin, Base):
    __tablename__ = "outbox_messages"
    topic: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("review_runs.id"), index=True)
    correlation_id: Mapped[str] = mapped_column(String(128))
    available_at: Mapped[datetime] = mapped_column(server_default=func.now())
    published_at: Mapped[datetime | None]
    publish_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    last_error: Mapped[str | None]
    __table_args__ = (
        Index(
            "ix_outbox_messages_unpublished",
            "available_at",
            postgresql_where=text("published_at IS NULL"),
        ),
    )


class Finding(IdMixin, CreatedMixin, Base):
    __tablename__ = "findings"
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("review_runs.id", ondelete="CASCADE"))
    position: Mapped[int]
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32))
    rule: Mapped[str | None] = mapped_column(String(64))
    category: Mapped[Category] = mapped_column(_enum(Category, "category"))
    severity: Mapped[Severity] = mapped_column(_enum(Severity, "severity"))
    path: Mapped[str]
    start_line: Mapped[int]
    end_line: Mapped[int]
    symbol: Mapped[str | None]
    title: Mapped[str]
    explanation: Mapped[str]
    trigger: Mapped[str]
    consequence: Mapped[str]
    evidence: Mapped[str]
    remediation: Mapped[str]
    placement: Mapped[FindingPlacement] = mapped_column(
        _enum(FindingPlacement, "placement"), default=FindingPlacement.PENDING
    )
    placement_reason: Mapped[str | None]
    # Where an inline comment goes, fixed at analysis time while the diff is at hand.
    comment_line: Mapped[int | None]
    comment_start_line: Mapped[int | None]
    github_comment_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)

    run: Mapped[ReviewRun] = relationship(back_populates="findings")
    __table_args__ = (
        UniqueConstraint("run_id", "fingerprint"),
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="line_range"),
    )


class Publication(CreatedMixin, Base):
    """The one review a run may create on GitHub."""

    __tablename__ = "publications"
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("review_runs.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[PublicationStatus] = mapped_column(_enum(PublicationStatus, "status"))
    github_review_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    html_url: Mapped[str | None]
    reconciled: Mapped[bool] = mapped_column(server_default=text("false"))
    published_at: Mapped[datetime | None]

    run: Mapped[ReviewRun] = relationship(back_populates="publication")
    __table_args__ = (
        CheckConstraint(
            "(status = 'published') = (github_review_id IS NOT NULL)",
            name="review_id_iff_published",
        ),
    )


class LLMCall(IdMixin, CreatedMixin, Base):
    """Usage per call, saved immediately so failed attempts still count against budgets."""

    __tablename__ = "llm_calls"
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("review_runs.id", ondelete="CASCADE"), index=True
    )
    attempt: Mapped[int]
    batch: Mapped[int]
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int]
    outcome: Mapped[str] = mapped_column(String(32))


class Feedback(IdMixin, CreatedMixin, Base):
    __tablename__ = "feedback"
    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("findings.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    verdict: Mapped[Verdict] = mapped_column(_enum(Verdict, "verdict"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("finding_id", "user_id"),)


class AuditLog(IdMixin, CreatedMixin, Base):
    __tablename__ = "audit_logs"
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workspaces.id"), index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    actor: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[str] = mapped_column(String(128))
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
