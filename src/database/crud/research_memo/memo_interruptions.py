"""Persist the verified pre-claim interruption and its queued recovery token."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, TypeGuard
from uuid import UUID, uuid4

from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    String,
    and_,
    cast,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from database.research_jobs.models import (
    EXECUTABLE_WORKFLOW_VERSION,
    ResearchJob,
    Status,
)
from database.financial.analysis_sets import GoldFinancialAnalysisSet
from database.financial.unavailability import FinancialUnavailability
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionAssessmentSet,
    QuestionCitedPassage,
)
from database.research_memo.models import ResearchMemoInterruption, ResearchMemoRun

DISPATCH_LEASE = timedelta(minutes=5)


type RecoveryStatus = Literal["interrupted", "queued", "delayed"]


class InterruptionReason(StrEnum):
    """Safe owner-facing categories for audited causes of interruption."""

    MEMO_START_FAILED = "memo_start_failed"
    VERIFIED_WORKER_FAILURE = "verified_worker_failure"
    DISPATCH_FAILED = "dispatch_failed"
    WRITER_INTERRUPTED = "writer_interrupted"


@dataclass(frozen=True)
class MemoPublications:
    """The exact saved evidence identities belonging to one job."""

    assessment_batch_id: UUID
    assessment_set_id: UUID
    financial_analysis_set_id: UUID | None


class MemoResumeUnavailable(ValueError):
    """The job or delivery is ineligible for memo recovery."""


def _has_cited_passage() -> ColumnElement[bool]:
    """Check the whole immutable assessment manifest without restoring its text."""
    return (
        select(QuestionCitedPassage.id)
        .join(
            QuestionAssessment,
            QuestionAssessment.id == QuestionCitedPassage.assessment_id,
        )
        .where(
            QuestionAssessment.batch_id == QuestionAssessmentSet.batch_id,
            QuestionAssessmentSet.assessment_ids.contains(
                func.jsonb_build_array(cast(QuestionAssessment.id, String))
            ),
        )
        .exists()
    )


def _writer_interrupted() -> ColumnElement[bool]:
    """Find an expired or cancelled claim on a selected run."""
    return or_(
        and_(
            ResearchMemoRun.status == "pending",
            ResearchMemoRun.claim_expires_at <= func.clock_timestamp(),
        ),
        and_(
            ResearchMemoRun.status == "failed",
            ResearchMemoRun.failure_snapshot["failure_type"].as_string() == "cancelled",
        ),
    )


@dataclass(frozen=True)
class _MemoEvidence:
    """The saved evidence identities an interruption pins for recovery."""

    assessment_set_id: UUID
    financial_analysis_set_id: UUID | None
    financial_unavailability_job_id: UUID | None


def _is_running_executable(job: ResearchJob | None) -> TypeGuard[ResearchJob]:
    """Accept only a running job on the executable workflow, as `record` requires."""
    return (
        job is not None
        and job.status == Status.RUNNING
        and job.workflow_version == EXECUTABLE_WORKFLOW_VERSION
    )


def _memo_evidence_query(
    job_id: UUID,
    run: Row[tuple[UUID, UUID | None, bool]] | None,
    publications: MemoPublications | None,
) -> Select[Any]:
    """Select the job's evidence sets with exactly one financial outcome.

    The selected run and the caller's publications, when given, pin the sets.
    """
    statement = (
        select(
            QuestionAssessmentBatch.id,
            QuestionAssessmentSet.id,
            GoldFinancialAnalysisSet.id,
            FinancialUnavailability.research_job_id,
            or_(GoldFinancialAnalysisSet.id.is_not(None), _has_cited_passage()).label(
                "has_memo_evidence"
            ),
        )
        .select_from(QuestionAssessmentBatch)
        .join(QuestionAssessmentSet)
        .outerjoin(
            GoldFinancialAnalysisSet,
            GoldFinancialAnalysisSet.research_job_id
            == QuestionAssessmentBatch.research_job_id,
        )
        .outerjoin(
            FinancialUnavailability,
            FinancialUnavailability.research_job_id
            == QuestionAssessmentBatch.research_job_id,
        )
        .where(QuestionAssessmentBatch.research_job_id == job_id)
    )
    available = and_(
        GoldFinancialAnalysisSet.id.is_not(None),
        FinancialUnavailability.research_job_id.is_(None),
    )
    unavailable = and_(
        GoldFinancialAnalysisSet.id.is_(None),
        FinancialUnavailability.research_job_id.is_not(None),
    )
    statement = statement.where(or_(available, unavailable))
    if run is not None:
        statement = statement.where(
            QuestionAssessmentSet.id == run.assessment_set_id,
            GoldFinancialAnalysisSet.id == run.financial_analysis_set_id,
        )
    if publications is not None:
        statement = statement.where(
            QuestionAssessmentBatch.id == publications.assessment_batch_id,
            QuestionAssessmentSet.id == publications.assessment_set_id,
            GoldFinancialAnalysisSet.id == publications.financial_analysis_set_id,
        )
    return statement


def _recoverable_jobs_query(job_ids: list[UUID]) -> Select[Any]:
    """Select running jobs with a stopped writer or a saved interruption.

    Each row carries the job ID, its interruption or None, the run's claim
    expiry, and the database clock.
    """
    return (
        select(
            ResearchJob.id,
            ResearchMemoInterruption,
            ResearchMemoRun.claim_expires_at,
            func.clock_timestamp(),
        )
        .select_from(ResearchJob)
        .outerjoin(
            ResearchMemoInterruption,
            ResearchMemoInterruption.research_job_id == ResearchJob.id,
        )
        .outerjoin(ResearchMemoRun, ResearchMemoRun.research_job_id == ResearchJob.id)
        .join(
            QuestionAssessmentSet,
            QuestionAssessmentSet.id
            == func.coalesce(
                ResearchMemoInterruption.assessment_set_id,
                ResearchMemoRun.assessment_set_id,
            ),
        )
        .where(
            ResearchJob.id.in_(job_ids),
            ResearchJob.status == Status.RUNNING,
            ResearchJob.workflow_version == EXECUTABLE_WORKFLOW_VERSION,
            or_(
                ResearchMemoInterruption.research_job_id.is_not(None),
                _writer_interrupted(),
            ),
            or_(
                func.coalesce(
                    ResearchMemoInterruption.financial_analysis_set_id,
                    ResearchMemoRun.financial_analysis_set_id,
                ).is_not(None),
                _has_cited_passage(),
            ),
        )
    )


def _recovery_state(
    interruption: ResearchMemoInterruption | None,
    claim_expires_at: datetime | None,
    now: datetime,
) -> tuple[RecoveryStatus, InterruptionReason] | None:
    """Report one job's recovery status, or None while a writer claim is live.

    Without an interruption row the stopped writer is interrupted. A dispatch
    lease is queued until it expires and delayed after. A token without a lease
    was claimed by a writer that has since stopped.
    """
    if claim_expires_at is not None and claim_expires_at > now:
        return None
    if interruption is None:
        return "interrupted", InterruptionReason.WRITER_INTERRUPTED
    status: RecoveryStatus = "interrupted"
    reason = InterruptionReason(interruption.reason)
    if interruption.dispatch_expires_at is not None:
        if interruption.dispatch_expires_at > now:
            status = "queued"
        else:
            status = "delayed"
    elif interruption.dispatch_token is not None:
        reason = InterruptionReason.WRITER_INTERRUPTED
    return status, reason


class MemoInterruptionRepository:
    """Manage recovery state under the same job lock used by memo claims."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def record(
        self,
        job_id: UUID,
        reason: InterruptionReason,
        *,
        publications: MemoPublications | None = None,
    ) -> bool:
        """Retain an interruption against the original evidence in an active job.

        Only `financial_memo/v2` jobs are recoverable. Before a writer is
        selected, the caller verifies the worker interruption. A selected writer
        becomes recoverable after its claim expires or its cancellation is saved.
        """
        job = await self._lock_job(job_id)
        if not _is_running_executable(job):
            return False
        run = await self._selected_run(job_id)
        if run is not None:
            if not run.can_resume:
                return False
            if reason == InterruptionReason.MEMO_START_FAILED:
                reason = InterruptionReason.WRITER_INTERRUPTED
        if await self.session.get(ResearchMemoInterruption, job_id) is not None:
            return True
        evidence = await self._memo_evidence(job_id, run, publications)
        if evidence is None:
            return False
        self.session.add(
            ResearchMemoInterruption(
                research_job_id=job_id,
                assessment_set_id=evidence.assessment_set_id,
                financial_analysis_set_id=evidence.financial_analysis_set_id,
                financial_unavailability_job_id=evidence.financial_unavailability_job_id,
                reason=reason,
            )
        )
        return True

    async def states(
        self, job_ids: list[UUID]
    ) -> dict[UUID, tuple[RecoveryStatus, InterruptionReason]]:
        """Show recoverable deliveries while hiding live claims and terminal jobs."""
        rows = await self.session.execute(_recoverable_jobs_query(job_ids))
        result: dict[UUID, tuple[RecoveryStatus, InterruptionReason]] = {}
        for job_id, interruption, claim_expires_at, now in rows:
            state = _recovery_state(interruption, claim_expires_at, now)
            if state is not None:
                result[job_id] = state
        return result

    async def reserve(self, job_id: UUID, user_id: UUID) -> UUID | None:
        """Reserve an owned recovery. A replacement token fences older deliveries."""
        if await self._lock_job(job_id, user_id=user_id) is None:
            raise PermissionError("Research job not found")
        state = (await self.states([job_id])).get(job_id)
        if state is None:
            raise MemoResumeUnavailable("This memo is not available to resume.")
        if state[0] == "queued":
            return None
        if await self.session.get(ResearchMemoInterruption, job_id) is None:
            if not await self.record(job_id, state[1]):
                raise MemoResumeUnavailable("This memo is not available to resume.")
            await self.session.flush()
        token = uuid4()
        await self.session.execute(
            update(ResearchMemoInterruption)
            .where(ResearchMemoInterruption.research_job_id == job_id)
            .values(
                dispatch_token=token,
                reason=state[1],
                dispatch_expires_at=func.clock_timestamp() + DISPATCH_LEASE,
            )
        )
        return token

    async def clear_dispatch(
        self, job_id: UUID, token: UUID, reason: InterruptionReason
    ) -> None:
        """Return an unsuccessful current delivery to its interrupted state."""
        await self._lock_job(job_id)
        row = await self.session.get(ResearchMemoInterruption, job_id)
        if (
            row is not None
            and row.dispatch_token == token
            and row.dispatch_expires_at is not None
        ):
            row.dispatch_token = None
            row.dispatch_expires_at = None
            row.reason = reason

    async def claimed_delivery_is_live(
        self, job_id: UUID, dispatch: UUID, claim: UUID
    ) -> bool:
        """Observe a competing writer using only its tokens and lease metadata."""
        return bool(
            await self.session.scalar(
                select(ResearchMemoRun.id)
                .join(
                    ResearchMemoInterruption,
                    ResearchMemoInterruption.research_job_id
                    == ResearchMemoRun.research_job_id,
                )
                .where(
                    ResearchMemoRun.research_job_id == job_id,
                    ResearchMemoInterruption.dispatch_token == dispatch,
                    ResearchMemoRun.claim_token == claim,
                    ResearchMemoRun.claim_expires_at > func.clock_timestamp(),
                )
            )
        )

    async def read_dispatch(
        self, job_id: UUID, token: UUID
    ) -> Row[tuple[UUID, str, UUID, UUID, UUID, UUID | None]] | None:
        """Read current delivery identities without restoring assessment evidence.

        The row holds the owner, ticker, packet, batch, assessment set and any
        Financial Analysis Set, in that order.
        """
        row = await self.session.execute(
            select(
                ResearchJob.user_id,
                ResearchJob.ticker,
                QuestionAssessmentBatch.packet_id,
                QuestionAssessmentSet.batch_id,
                ResearchMemoInterruption.assessment_set_id,
                ResearchMemoInterruption.financial_analysis_set_id,
            )
            .select_from(ResearchMemoInterruption)
            .join(
                ResearchJob, ResearchJob.id == ResearchMemoInterruption.research_job_id
            )
            .join(
                QuestionAssessmentSet,
                QuestionAssessmentSet.id == ResearchMemoInterruption.assessment_set_id,
            )
            .join(QuestionAssessmentBatch)
            .outerjoin(
                GoldFinancialAnalysisSet,
                GoldFinancialAnalysisSet.id
                == ResearchMemoInterruption.financial_analysis_set_id,
            )
            .outerjoin(
                FinancialUnavailability,
                FinancialUnavailability.research_job_id
                == ResearchMemoInterruption.financial_unavailability_job_id,
            )
            .where(
                ResearchJob.id == job_id,
                ResearchJob.status == Status.RUNNING,
                QuestionAssessmentBatch.research_job_id == job_id,
                ResearchJob.workflow_version == EXECUTABLE_WORKFLOW_VERSION,
                or_(
                    GoldFinancialAnalysisSet.research_job_id == job_id,
                    and_(
                        FinancialUnavailability.research_job_id == job_id,
                        _has_cited_passage(),
                    ),
                ),
                ResearchMemoInterruption.dispatch_token == token,
            )
        )
        return row.one_or_none()

    async def verify_delivery(
        self,
        job_id: UUID,
        token: UUID | None,
        publications: MemoPublications,
    ) -> None:
        """Fence stale tokens under the same job lock used for evidence selection."""
        row = await self.session.get(ResearchMemoInterruption, job_id)
        if row is None and token is None:
            return
        if (
            row is None
            or token is None
            or row.dispatch_token != token
            or row.assessment_set_id != publications.assessment_set_id
            or row.financial_analysis_set_id != publications.financial_analysis_set_id
            or (
                publications.financial_analysis_set_id is None
                and row.financial_unavailability_job_id != job_id
            )
        ):
            raise MemoResumeUnavailable("Memo recovery delivery is stale or mismatched")

    async def writer_claimed(self, job_id: UUID) -> None:
        """End the queue reservation while retaining its token for redelivery."""
        await self.session.execute(
            update(ResearchMemoInterruption)
            .where(ResearchMemoInterruption.research_job_id == job_id)
            .values(dispatch_expires_at=None)
        )

    async def _lock_job(
        self, job_id: UUID, *, user_id: UUID | None = None
    ) -> ResearchJob | None:
        statement = (
            select(ResearchJob)
            .where(ResearchJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user_id is not None:
            statement = statement.where(ResearchJob.user_id == user_id)
        return await self.session.scalar(statement)

    async def _selected_run(
        self, job_id: UUID
    ) -> Row[tuple[UUID, UUID | None, bool]] | None:
        """Read the selected run's evidence pins and whether its writer stopped."""
        return (
            await self.session.execute(
                select(
                    ResearchMemoRun.assessment_set_id,
                    ResearchMemoRun.financial_analysis_set_id,
                    _writer_interrupted().label("can_resume"),
                ).where(ResearchMemoRun.research_job_id == job_id)
            )
        ).one_or_none()

    async def _memo_evidence(
        self,
        job_id: UUID,
        run: Row[tuple[UUID, UUID | None, bool]] | None,
        publications: MemoPublications | None,
    ) -> _MemoEvidence | None:
        """Find the job's single saved evidence set that can support a memo.

        Returns None unless exactly one set matches the run and publication
        pins and it holds financial analysis or a cited passage.
        """
        statement = _memo_evidence_query(job_id, run, publications).limit(2)
        rows = (await self.session.execute(statement)).all()
        if len(rows) != 1 or not rows[0].has_memo_evidence:
            return None
        _, assessment_id, financial_id, unavailable_job_id, _ = rows[0]
        return _MemoEvidence(
            assessment_set_id=assessment_id,
            financial_analysis_set_id=financial_id,
            financial_unavailability_job_id=unavailable_job_id,
        )
