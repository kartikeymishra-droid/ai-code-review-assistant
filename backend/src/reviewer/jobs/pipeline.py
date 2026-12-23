"""One review job from claim to published review."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass

import structlog
from billiard.exceptions import SoftTimeLimitExceeded
from sqlalchemy import delete, func, select
from sqlalchemy.orm import joinedload

from reviewer.analysis.diff import inline_position
from reviewer.analysis.engine import (
    PROMPT_VERSION,
    AnalysisResult,
    AnalysisUnusable,
    CallRecord,
    analyze,
    retrieval_config,
)
from reviewer.config import Settings
from reviewer.db import transaction
from reviewer.errors import PermanentError, RejectedByGitHub, TransientError
from reviewer.github.client import PinnedRevision, PullRequest, RemoteReview, RepositoryClient
from reviewer.github.publish import comment_ids, find_our_review, inline_comments, review_body
from reviewer.jobs import runs
from reviewer.jobs.runs import Lease, LeaseLost
from reviewer.llm.base import LLMProvider
from reviewer.models import (
    Finding,
    FindingPlacement,
    InstallationStatus,
    LLMCall,
    Publication,
    PublicationStatus,
    Repository,
    ReviewRun,
)
from reviewer.observability import get_logger

log = get_logger(__name__)

ClientFactory = Callable[[Settings, int, int, str], RepositoryClient]


class Superseded(Exception):
    pass


@dataclass
class Job:
    settings: Settings
    provider: LLMProvider
    client_factory: ClientFactory = RepositoryClient

    def process(self, run_id: uuid.UUID) -> str:
        """Returns the resulting state, for logs and tests. Does not raise for expected failures."""
        lease = runs.claim(run_id, self.settings)
        if lease is None:
            log.info("job_skipped", run_id=str(run_id), reason="not waiting")
            return "skipped"
        with structlog.contextvars.bound_contextvars(run_id=str(run_id), attempt=lease.attempt):
            log.info("run_started")
            try:
                outcome = self._process(lease)
            except LeaseLost:
                log.warning("lease_lost")
                return "lease_lost"
            log.info("run_finished", outcome=outcome)
            return outcome

    def _process(self, lease: Lease) -> str:
        try:
            self._execute(lease)
            return "succeeded"
        except Superseded as exc:
            runs.supersede(lease, str(exc))
            return "superseded"
        except TransientError as exc:
            log.warning("run_transient_error", error_code=exc.code, reason=exc.message)
            return runs.retry_or_fail(
                lease, exc.code, exc.message, self.settings, exc.retry_after
            ).value
        except PermanentError as exc:
            log.warning("run_permanent_error", error_code=exc.code, reason=exc.message)
            runs.fail(lease, exc.code, exc.message)
            return "failed"
        except LeaseLost:
            raise
        except SoftTimeLimitExceeded:
            log.warning("run_time_limit")
            return runs.retry_or_fail(
                lease, "time_limit", "The review took too long", self.settings
            ).value
        except Exception:
            # A bug or an outage we did not classify. Bounded retries, details only in the log.
            log.exception("run_unexpected_error")
            return runs.retry_or_fail(
                lease, "internal_error", "Unexpected internal error", self.settings
            ).value

    def _execute(self, lease: Lease) -> None:
        with transaction() as session:
            run = runs.owned(session, lease)
            repo = session.scalars(
                select(Repository)
                .where(Repository.id == run.repository_id)
                .options(joinedload(Repository.installation))
            ).one()
            if not repo.is_active or repo.installation.status != InstallationStatus.ACTIVE:
                raise PermanentError(
                    "installation_inactive", "The GitHub App no longer has access to the repository"
                )
            analyzed = run.analyzed_at is not None
            if not analyzed and (problem := runs.budget_problem(session, run, self.settings)):
                raise PermanentError("repository_budget_exceeded", problem)
            client = self.client_factory(
                self.settings,
                repo.installation.github_installation_id,
                repo.github_repository_id,
                repo.full_name,
            )
        if not analyzed:
            self._analyze(lease, client, run, self._current_pull(client, run))
        self._publish(lease, client, run)

    def _current_pull(self, client: RepositoryClient, run: ReviewRun) -> PullRequest:
        pull = client.get_pull(run.pr_number)
        if pull.state != "open":
            raise Superseded("The pull request was closed")
        if pull.head_sha != run.head_sha:
            raise Superseded(f"The pull request moved to {pull.head_sha[:7]}")
        return pull

    # --- Analysis -----------------------------------------------------------

    def _analyze(
        self, lease: Lease, client: RepositoryClient, run: ReviewRun, pull: PullRequest
    ) -> None:
        def record(call: CallRecord) -> None:
            r = call.response
            with transaction() as session:
                session.add(
                    LLMCall(
                        run_id=lease.run_id, attempt=lease.attempt, batch=call.batch,
                        provider=self.provider.name, model=r.model, input_tokens=r.input_tokens,
                        output_tokens=r.output_tokens, estimated_cost_usd=r.estimated_cost_usd,
                        latency_ms=r.latency_ms, outcome=call.outcome,
                    )
                )  # fmt: skip

        with transaction() as session:
            owned = runs.owned(session, lease)
            owned.provider = self.provider.name
            owned.model = self.provider.model
            owned.prompt_version = PROMPT_VERSION
            owned.retrieval_config = retrieval_config(self.settings)
        try:
            result = analyze(
                PinnedRevision(client, run.base_sha, run.head_sha),
                self.provider,
                self.settings,
                title=pull.title,
                description=pull.body,
                on_call=record,
            )
        except AnalysisUnusable as exc:
            raise PermanentError(
                "model_output_invalid", "The model did not return usable output"
            ) from exc
        self._save(lease, result)

    def _save(self, lease: Lease, result: AnalysisResult) -> None:
        with transaction() as session:
            run = runs.owned(session, lease)
            reported = set(
                session.scalars(
                    select(Finding.fingerprint)
                    .join(ReviewRun, ReviewRun.id == Finding.run_id)
                    .where(
                        ReviewRun.repository_id == run.repository_id,
                        ReviewRun.pr_number == run.pr_number,
                        ReviewRun.id != run.id,
                        Finding.placement.in_([FindingPlacement.INLINE, FindingPlacement.SUMMARY]),
                        select(Publication.run_id)
                        .where(
                            Publication.run_id == ReviewRun.id,
                            Publication.status == PublicationStatus.PUBLISHED,
                        )
                        .exists(),
                    )
                )
            )
            session.execute(delete(Finding).where(Finding.run_id == run.id))
            to_publish = 0
            for position, item in enumerate(result.findings):
                d = item.draft
                finding = Finding(
                    run_id=run.id, position=position, fingerprint=item.fingerprint,
                    source=item.source, rule=item.rule, symbol=item.symbol, category=d.category,
                    severity=d.severity, path=d.file, start_line=d.start_line, end_line=d.end_line,
                    title=d.title, explanation=d.explanation, trigger=d.trigger,
                    consequence=d.consequence, evidence=d.evidence, remediation=d.remediation,
                )  # fmt: skip
                where = inline_position(result.units[d.file].hunks, d.start_line, d.end_line)
                if item.fingerprint in reported:
                    finding.placement = FindingPlacement.PREVIOUSLY_REPORTED
                elif to_publish >= self.settings.max_findings_per_run:
                    finding.placement = FindingPlacement.OVER_LIMIT
                elif where is None:
                    to_publish += 1
                    finding.placement = FindingPlacement.SUMMARY
                    finding.placement_reason = "The lines are not part of the diff"
                else:
                    to_publish += 1
                    finding.placement = FindingPlacement.INLINE
                    finding.comment_line = where.line
                    finding.comment_start_line = where.start_line
                session.add(finding)
            run.coverage = result.coverage
            run.rejected = result.rejected
            run.analyzed_at = func.now()
        log.info("analysis_saved", findings=len(result.findings), rejected=result.rejected)

    # --- Publishing ---------------------------------------------------------

    def _publish(self, lease: Lease, client: RepositoryClient, run: ReviewRun) -> None:
        """Send at most one review per run, as far as GitHub's API allows.

        The "sending" row is committed before the request. If it already exists, an earlier
        attempt may have reached GitHub, so look for its review before sending again.
        """
        app_slug = self.settings.github_app_slug
        with transaction() as session:
            owned = runs.owned(session, lease)
            publication = session.get(Publication, owned.id)
            findings = list(
                session.scalars(
                    select(Finding)
                    .where(
                        Finding.run_id == owned.id,
                        Finding.placement.in_([FindingPlacement.INLINE, FindingPlacement.SUMMARY]),
                    )
                    .order_by(Finding.position)
                )
            )
            attempted_before = publication is not None
            if publication is not None and publication.status != PublicationStatus.SENDING:
                runs.succeed(session, owned)
                return
            if not findings:
                session.add(
                    Publication(run_id=owned.id, status=PublicationStatus.NOTHING_TO_PUBLISH)
                )
                runs.succeed(session, owned)
                return
            body = review_body(owned, findings)

        # Reconcile before anything else: if the review exists, it must be recorded even when
        # the pull request has moved on since.
        if attempted_before:
            existing = find_our_review(client.list_reviews(run.pr_number), run.id, app_slug)
            if existing is not None:
                log.info("review_reconciled", review_id=existing.id)
                self._record(lease, client, run, existing, reconciled=True)
                return
        # Analysis took a while, so check the revision again right before sending.
        self._current_pull(client, run)
        if not attempted_before:
            with transaction() as session:
                runs.owned(session, lease)
                session.add(Publication(run_id=run.id, status=PublicationStatus.SENDING))

        comments = inline_comments(findings)
        try:
            review = client.create_review(run.pr_number, run.head_sha, body, comments)
        except RejectedByGitHub:
            if not comments:
                raise
            # GitHub refuses the whole review if one position is bad. Nothing was created.
            log.warning("inline_comments_rejected", count=len(comments))
            with transaction() as session:
                owned = runs.owned(session, lease)
                findings = list(
                    session.scalars(
                        select(Finding)
                        .where(Finding.id.in_([f.id for f in findings]))
                        .order_by(Finding.position)
                    )
                )
                for finding in findings:
                    if finding.placement == FindingPlacement.INLINE:
                        finding.placement = FindingPlacement.SUMMARY
                        finding.placement_reason = "GitHub did not accept the line position"
                body = review_body(owned, findings)
            review = client.create_review(run.pr_number, run.head_sha, body, [])
        self._record(lease, client, run, review, reconciled=False)

    def _record(
        self, lease: Lease, client: RepositoryClient, run: ReviewRun, review: RemoteReview,
        *, reconciled: bool,
    ) -> None:  # fmt: skip
        # The review exists now whatever happens to our lease, so save its ID unconditionally.
        with transaction() as session:
            publication = session.get(Publication, run.id, with_for_update=True)
            if publication is not None:
                publication.status = PublicationStatus.PUBLISHED
                publication.github_review_id = review.id
                publication.html_url = review.html_url
                publication.reconciled = reconciled
                publication.published_at = func.now()
        try:
            ids = comment_ids(client.list_review_comments(run.pr_number, review.id))
        except (TransientError, PermanentError) as exc:
            # Only links to single comments are lost. Not worth failing a delivered review.
            log.warning("comment_ids_unavailable", error_code=exc.code)
            ids = {}
        with transaction() as session:
            owned = runs.owned(session, lease)
            for finding in session.scalars(select(Finding).where(Finding.run_id == run.id)):
                finding.github_comment_id = ids.get(finding.fingerprint)
            runs.succeed(session, owned)
