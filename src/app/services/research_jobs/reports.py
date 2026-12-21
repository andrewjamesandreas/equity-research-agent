"""Report an owner's ResearchJobs as API responses.

A report is an owned, read-only view of a ResearchJob: its place in the owner's
job history, a submission acknowledgement, its outcome, or its saved Research
Memo and its sources. Each report checks that the caller owns the job, returns
an API schema defined here and never changes job state or commits. The
owner-facing message for each unsuccessful outcome is chosen here.
"""

from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Literal, assert_never
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, computed_field
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_analysis import display_units, peer_results, results
from app.domain.standardized_facts import drafts, memo as memo_facts, ttm
from app.domain import financial_analysis_sets
from app.services.research_jobs.question_assessment import citations, contracts
from app.services.research_jobs.research_memo import (
    charts as memo_charts,
    inputs,
    output,
    runs,
)
from database.crud.documents import (
    sec_filing_processing_jobs,
    sec_retrieval_configurations,
)
from database.crud.research_jobs import allowances, jobs as crud_jobs
from database.crud.research_memo import memo_interruptions
from database.crud.research_memo import completed_job_questions, research_memos
from database.research_jobs import models
from database.session import async_session_factory


class MemoRecoverySchema(BaseModel):
    """Owner-facing reason and delivery state for saved memo recovery."""

    status: memo_interruptions.RecoveryStatus
    reason: memo_interruptions.InterruptionReason


class ResearchJobListItemSchema(BaseModel):
    """Lightweight identity and lifecycle data for a ResearchJob."""

    model_config = ConfigDict(from_attributes=True)

    research_job_id: UUID
    ticker: str
    status: models.Status
    last_updated: datetime
    custom_configuration: bool = False
    message: str | None = Field(default=None, exclude_if=lambda value: value is None)
    memo_recovery: MemoRecoverySchema | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ResearchJobAcceptedSchema(BaseModel):
    """Acknowledgement that a submission identity was accepted as a ResearchJob."""

    research_job_id: UUID
    submission_id: UUID | None
    ticker: str
    status: models.Status
    accepted: Literal[True] = True
    replayed: bool
    """Whether this acknowledges an earlier submission with the same identity."""
    message: str = "Research job accepted. Check its saved status and memo."
    """The acceptance notice, or why an already-ended job was unsuccessful."""


class ResearchJobStatusSchema(BaseModel):
    """A ResearchJob that has no memo to return, and why."""

    research_job_id: UUID
    ticker: str
    status: models.Status
    message: str


class ResearchJobMemoSchema(BaseModel):
    """Saved memo content and authoritative citations, independent of job status."""

    memo_id: UUID
    research_job_id: UUID
    ticker: str
    assessment_set_id: UUID
    assessment_batch_id: UUID
    research_memo: str
    assumptions: list[output.Assumption]
    ranked_research_backlog: list[output.RankedResearchBacklogItem]
    cited_passages: tuple[contracts.CitedPassage, ...]
    created_at: datetime
    completed_at: datetime


class FinancialEvidenceSchema(financial_analysis_sets.FinancialEvidenceReference):
    """Saved cited evidence with units for presenting its scalar values."""

    @computed_field
    @property
    def display_units(self) -> dict[str, dict[str, str]]:
        """Index each display unit by its raw unit and metric or formula ID."""
        units: dict[str, dict[str, str]] = {}
        for metric, unit in _metric_units(self.observation):
            if unit:
                units.setdefault(unit, {})[metric] = (
                    display_units.financial_display_unit(unit, metric)
                )
        return units


class FinancialChartSchema(memo_charts.ResolvedMemoChart):
    """Saved chart with a display unit shared by its compatible series."""

    @computed_field
    @property
    def display_unit(self) -> str:
        """Resolve the unit shared by every series in the verified chart."""
        return display_units.financial_display_unit(self.unit, self.series[0].metric)


class ResearchJobFinancialMemoSchema(ResearchJobMemoSchema):
    """Saved financial memo with cited evidence and the complete selected analysis."""

    cited_financial_evidence: tuple[FinancialEvidenceSchema, ...]
    financial_analysis: financial_analysis_sets.FinancialAnalysisSet
    charts: tuple[FinancialChartSchema, ...] = Field(
        default=(), exclude_if=lambda v: not v
    )


class QuestionLabelSchema(BaseModel):
    """Question wording and category preserved when the job was submitted."""

    model_config = ConfigDict(from_attributes=True)

    research_question: str
    category: str


class SavedQuestionSchema(BaseModel):
    """Public question fields and references to independently readable SEC evidence."""

    model_config = ConfigDict(from_attributes=True)

    assessment_id: UUID
    question: QuestionLabelSchema
    status: contracts.AssessmentStatus
    answer: str | None
    findings: tuple[contracts.EvidenceFinding, ...]
    conflicts: tuple[contracts.EvidenceConflict, ...]
    missing_information: tuple[str, ...]
    assessment_rationale: str
    limitations: tuple[str, ...]


type SavedMemoSchema = ResearchJobFinancialMemoSchema | ResearchJobMemoSchema
"""A saved financial memo, or one written from SEC filings only."""

INSUFFICIENT_EVIDENCE_MESSAGE = (
    "Filings were found, but the research questions yielded no citable evidence "
    "for a memo."
)
RESEARCH_JOB_FAILED_MESSAGE = "Research job failed."
"""Message for a cause without its own message, or a job failed before causes."""

_FAILURE_MESSAGES: dict[models.ResearchJobFailureCause, str] = {
    models.ResearchJobFailureCause.WORKER_STOPPED: (
        "The worker preparing SEC evidence stopped before it finished. "
        "Start a new research job."
    ),
    models.ResearchJobFailureCause.RETIRED_RESEARCH_FORMAT: (
        "This job used an older research format and can't produce a memo. "
        "Start a new job for this company."
    ),
}
"""Messages for failure causes that need no saved filing identifiers."""

_FILING_FAILURE_CAUSES = frozenset(
    {
        models.ResearchJobFailureCause.SEC_UNAVAILABLE,
        models.ResearchJobFailureCause.SEC_FILING_UNSEARCHABLE,
    }
)
"""Causes whose message names the filing that the job's SEC job could not use."""


async def list_research_jobs(
    session: AsyncSession, user_id: UUID
) -> list[ResearchJobListItemSchema]:
    """Report the user's ResearchJobs, newest first."""
    jobs = await crud_jobs.ResearchJobRepository(session).get_by_user(user_id)
    return await _job_history(session, jobs, user_id)


async def read_submission(
    session: AsyncSession, submission_id: UUID, user_id: UUID
) -> ResearchJobAcceptedSchema | None:
    """Acknowledge again the owned ResearchJob accepted for a submission identity.

    Returns None when the user has no job for ``submission_id``.
    """
    job = await crud_jobs.ResearchJobRepository(session).get_by_submission_private(
        submission_id, user_id
    )
    if job is None:
        return None
    return await acknowledge_submission(session, job, replayed=True)


async def acknowledge_submission(
    session: AsyncSession, job: models.ResearchJob, *, replayed: bool
) -> ResearchJobAcceptedSchema:
    """Acknowledge an accepted job its owner has loaded, with any unsuccessful outcome.

    A job that failed during acceptance, such as a failed dispatch, reports its
    reason in place of the acceptance message.
    """
    acknowledgement = ResearchJobAcceptedSchema(
        research_job_id=job.id,
        submission_id=job.submission_id,
        ticker=job.ticker,
        status=job.status,
        replayed=replayed,
    )
    outcome = (await _outcome_messages(session, [job], job.user_id)).get(job.id)
    if outcome is None:
        return acknowledgement
    return acknowledgement.model_copy(update={"message": outcome})


async def read_research_job_outcome(
    session: AsyncSession, research_job_id: UUID, user_id: UUID
) -> SavedMemoSchema | ResearchJobStatusSchema | None:
    """Read an owned job's outcome: its saved memo or why it was unsuccessful.

    Returns None while the job has no outcome, including a completed job whose
    workflow saves no memo.

    Raises:
        LookupError: The job is missing or foreign, or completed without a
            saved successful memo.
    """
    job = await _reloaded_owned_job(session, research_job_id, user_id)
    if job.status in models.Status.UNSUCCESSFUL:
        return await _unsuccessful_outcome(session, job)
    if job.status != models.Status.COMPLETED or job.workflow_version not in (
        models.MEMO_WORKFLOW_VERSIONS
    ):
        return None
    memo = await _saved_memo(session, job)
    if memo is None:
        raise LookupError(f"ResearchJob {research_job_id} has no saved memo")
    return memo


async def read_saved_memo(
    session: AsyncSession, research_job_id: UUID, user_id: UUID
) -> SavedMemoSchema | None:
    """Read an owned job's saved successful memo, whatever the job's status.

    Returns None for a missing or foreign job, or one without a completed memo.

    Raises:
        ValueError: The completed memo lacks its batch or completion time.
    """
    job = await crud_jobs.ResearchJobRepository(session).get_by_id_private(
        research_job_id, user_id
    )
    if job is None:
        return None
    return await _saved_memo(session, job)


async def read_allowance(
    session: AsyncSession, user_id: UUID
) -> allowances.ResearchAllowance:
    """Read the user's remaining research submission allowance."""
    return await allowances.ResearchAllowanceRepository(session).get(user_id)


async def read_questions(
    session: AsyncSession, research_job_id: UUID, user_id: UUID
) -> list[SavedQuestionSchema] | None:
    """Read the assessments behind an owned published memo, or None."""
    saved = await completed_job_questions.read_questions(
        session, research_job_id, user_id
    )
    if saved is None:
        return None
    questions = TypeAdapter(tuple[inputs.MemoQuestionAssessment, ...]).validate_python(
        saved
    )
    return [SavedQuestionSchema.model_validate(item) for item in questions]


async def read_question_passage(
    session: AsyncSession, research_job_id: UUID, user_id: UUID, passage_id: UUID
) -> contracts.CitedPassage | None:
    """Read a passage cited by an owned published memo's assessments, or None."""
    saved = await completed_job_questions.read_question_passage(
        session, research_job_id, user_id, passage_id
    )
    return contracts.CitedPassage.model_validate(saved) if saved is not None else None


async def read_published_memo_citation(
    session: AsyncSession, research_job_id: UUID, user_id: UUID, passage_id: UUID
) -> contracts.CitedPassage | None:
    """Read a passage cited by an owned completed memo, or None."""
    saved = await research_memos.read_published_memo_citation(
        session, research_job_id, user_id, passage_id
    )
    return contracts.CitedPassage.model_validate(saved) if saved is not None else None


async def _job_history(
    session: AsyncSession, jobs: Sequence[models.ResearchJob], user_id: UUID
) -> list[ResearchJobListItemSchema]:
    """Report owned jobs with their outcome and memo recovery."""
    job_ids = [job.id for job in jobs]
    outcomes = await _outcome_messages(session, jobs, user_id)
    private_configurations = (
        await sec_retrieval_configurations.SecRetrievalConfigurationRepository(
            session
        ).get_private_ids([job.sec_retrieval_configuration_id for job in jobs], user_id)
    )
    recoveries = {
        job_id: MemoRecoverySchema(status=status, reason=reason)
        for job_id, (status, reason) in (
            await memo_interruptions.MemoInterruptionRepository(session).states(job_ids)
        ).items()
    }
    return [
        ResearchJobListItemSchema(
            research_job_id=job.id,
            ticker=job.ticker,
            status=job.status,
            last_updated=job.last_updated,
            custom_configuration=(
                job.sec_retrieval_configuration_id in private_configurations
            ),
            message=outcomes.get(job.id),
            memo_recovery=recoveries.get(job.id),
        )
        for job in jobs
    ]


async def _unsuccessful_outcome(
    session: AsyncSession, job: models.ResearchJob
) -> ResearchJobStatusSchema:
    """Report why an owned job ended without a memo."""
    outcomes = await _outcome_messages(session, [job], job.user_id)
    return ResearchJobStatusSchema(
        research_job_id=job.id,
        ticker=job.ticker,
        status=job.status,
        message=outcomes[job.id],
    )


async def _outcome_messages(
    session: AsyncSession, jobs: Sequence[models.ResearchJob], user_id: UUID
) -> dict[UUID, str]:
    """Map each owned unsuccessful job to the reason its owner reads.

    A job failed before causes were recorded has no cause and reads the generic
    message. Failure detail is internal and never shown.
    """
    failed = [job for job in jobs if job.status == models.Status.FAILED]
    filings = await sec_filing_processing_jobs.SecFilingProcessingJobRepository(
        session
    ).unsearchable_filings(
        [job.id for job in failed if job.failure_cause in _FILING_FAILURE_CAUSES],
        user_id,
    )
    messages = {
        job.id: INSUFFICIENT_EVIDENCE_MESSAGE
        for job in jobs
        if job.status == models.Status.INSUFFICIENT_EVIDENCE
    }
    for job in failed:
        messages[job.id] = _failure_message(job.failure_cause, filings.get(job.id))
    return messages


def _failure_message(
    cause: models.ResearchJobFailureCause | None,
    filing: models.UnsearchableFiling | None = None,
) -> str:
    """Return the owner's message for a failed ResearchJob.

    Args:
        cause: The saved failure cause, or None for a job failed before causes
            were recorded.
        filing: The safe identifiers of the filing the job's SEC job could not
            use. Only filing causes read it.

    Returns:
        The cause's message, or `RESEARCH_JOB_FAILED_MESSAGE` for a cause without
        one or a filing cause whose filing is unknown.
    """
    if filing is not None:
        if cause == models.ResearchJobFailureCause.SEC_UNAVAILABLE:
            return (
                f"Filing preparation failed. SEC filing {filing.accession} could not "
                "be downloaded because SEC was temporarily unavailable. Retrying "
                "later may succeed. Question searches did not run."
            )
        if cause == models.ResearchJobFailureCause.SEC_FILING_UNSEARCHABLE:
            return (
                f"Filing preparation failed. SEC filing {filing.accession} could not "
                f"be prepared for search under {filing.policy_name}. Question "
                "searches did not run."
            )
    if cause is None:
        return RESEARCH_JOB_FAILED_MESSAGE
    return _FAILURE_MESSAGES.get(cause, RESEARCH_JOB_FAILED_MESSAGE)


async def _reloaded_owned_job(
    session: AsyncSession, research_job_id: UUID, user_id: UUID
) -> models.ResearchJob:
    """Load an owned job, refreshing it if ``session`` already holds it.

    Workers commit through other sessions, so a held job's status can be stale.

    Raises:
        LookupError: The job is missing or belongs to another user.
    """
    job = await crud_jobs.ResearchJobRepository(session).get_by_id_private(
        research_job_id, user_id
    )
    if job is None:
        raise LookupError(f"ResearchJob {research_job_id} not found")
    await session.refresh(job)
    return job


async def _saved_memo(
    session: AsyncSession, job: models.ResearchJob
) -> SavedMemoSchema | None:
    """Read an owned job's completed memo, or None if it has none.

    Raises:
        ValueError: The completed memo lacks its batch or completion time.
    """
    saved = await research_memos.ResearchMemoRepository.for_session(
        session,
        async_session_factory,
        supported_versions=citations.SUPPORTED_ASSESSMENT_VERSIONS,
    ).get_for_research_job(job.id, job.user_id)
    if saved is None or saved.status != "completed" or saved.output is None:
        return None
    return _memo_schema(saved, job)


def _memo_schema(
    saved: runs.SavedResearchMemoRun, job: models.ResearchJob
) -> SavedMemoSchema:
    """Shape a completed memo run as the financial or the SEC-only memo.

    Raises:
        ValueError: The run lacks its batch or completion time.
    """
    batch_id = saved.inputs.context.assessment_batch_id
    if batch_id is None or saved.completed_at is None or saved.output is None:
        raise ValueError("Saved memo is missing completion metadata")
    memo = {
        "memo_id": saved.id,
        "research_job_id": job.id,
        "ticker": job.ticker,
        "assessment_set_id": saved.inputs.assessment_set_id,
        "assessment_batch_id": batch_id,
        "research_memo": saved.output.research_memo,
        "assumptions": saved.output.assumptions,
        "ranked_research_backlog": saved.output.ranked_research_backlog,
        "cited_passages": saved.cited_passages,
        "created_at": saved.created_at,
        "completed_at": saved.completed_at,
    }
    match saved.inputs.writer:
        case inputs.MemoWriter.FILINGS_ONLY:
            return ResearchJobMemoSchema.model_validate(memo)
        case inputs.MemoWriter.FINANCIAL:
            return ResearchJobFinancialMemoSchema.model_validate(
                {
                    **memo,
                    "cited_financial_evidence": saved.cited_financial_evidence,
                    "financial_analysis": saved.inputs.financial_snapshot(),
                    "charts": saved.output.charts,
                },
                from_attributes=True,
            )
        case _:
            assert_never(saved.inputs.writer)


def _metric_units(
    observation: financial_analysis_sets.FinancialObservation,
) -> Iterator[tuple[str, str | None]]:
    if isinstance(observation, drafts.FinancialFactDraft):
        for metric in observation.key_line_items:
            yield metric, observation.metric_units.get(metric)
    elif isinstance(observation, memo_facts.QuoteFactDraft):
        yield "market_price", "currency_per_share"
    elif isinstance(observation, results.CalculationResult):
        yield observation.formula_id, observation.unit
        for item in observation.inputs:
            yield item.metric, item.unit
    elif isinstance(observation, ttm.SavedTtmFactSnapshot):
        for measure in observation.measures:
            yield measure.metric or measure.source_field, measure.unit
    elif isinstance(observation, peer_results.PeerMetricComparison):
        yield observation.metric, observation.unit
        for peer in (observation.subject, *observation.peers):
            if (measure := peer.measure) is not None:
                yield measure.metric or measure.source_field, measure.unit
