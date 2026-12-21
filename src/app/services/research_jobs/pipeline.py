"""Run a ResearchJob from startup to its saved Research Memo.

The task queue delivers a new job to `run_full_pipeline` and a resumed memo to
`resume_saved_memo`:

    run_full_pipeline
    ├── start_research_job
    ├── financial_evidence ‖ sec_evidence → question_assessment
    │   (prepare_financial_evidence ‖ prepare_sec_research)
    ├── no usable evidence → conclude insufficient evidence
    └── research_memo (delivery.deliver)

    resume_saved_memo
    └── research_memo (delivery.resume), from the interrupted delivery's evidence

The worker commits each ResearchJob transition in its own short transaction.
`database.crud.research_jobs.lifecycle` owns the transition rules.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.regulatory_filings import policies
from app.services.research_jobs.sec_evidence import packets, retrieval
from app.services.research_jobs.financial_evidence import preparation
from app.domain import financial_acquisitions, financial_analysis_sets
from app.services.research_jobs.question_assessment import (
    assessment_set as qa_assessment_set,
    contracts,
    inputs,
)
from app.services.research_jobs.research_memo import delivery
from database.crud import claims
from database.crud.research_jobs import jobs as crud_jobs, lifecycle
from database.research_jobs import models
from database.session import async_session_factory

logger = logging.getLogger(__name__)


async def run_full_pipeline(research_job_id: uuid.UUID) -> None:
    """Execute the `financial_memo/v2` workflow without graph or DCF execution.

    Jobs pinned to any other workflow fail explicitly when they start.
    Preparation branches share a lifetime: failure or cancellation drains both.
    Once memo execution begins, only its fenced transactions may conclude the job.
    """
    context = await start_research_job(
        research_job_id, session_factory=async_session_factory
    )
    if context is None:
        return
    financial = asyncio.create_task(
        preparation.prepare_financial_evidence(
            research_job_id, context.user_id, session_factory=async_session_factory
        )
    )
    sec = asyncio.create_task(prepare_sec_research(research_job_id, context))
    try:
        financial_set, sec_preparation = await _await_branches(financial, sec)
        assessment_set = sec_preparation.assessment_set
        if not _has_usable_evidence(financial_set, assessment_set):
            await _commit_job_transition(
                async_session_factory,
                lambda jobs: jobs.conclude_insufficient_evidence(
                    research_job_id, context.user_id
                ),
            )
            return
    except claims.ResearchJobInactiveError:
        return
    except Exception as error:
        logger.exception("ResearchJob %s preparation failed", research_job_id)
        await _commit_job_transition(
            async_session_factory, _preparation_failure(research_job_id, error, sec)
        )
        raise

    financial_id = (
        None
        if isinstance(financial_set, financial_acquisitions.FinancialUnavailable)
        else financial_set.id
    )
    await delivery.deliver(
        assessment_set, financial_id, session_factory=async_session_factory
    )


async def resume_saved_memo(research_job_id: uuid.UUID, token: uuid.UUID) -> None:
    """Resume an interrupted memo delivery from its saved evidence."""
    await delivery.resume(research_job_id, token, session_factory=async_session_factory)


@dataclass(frozen=True)
class ResearchJobExecutionContext:
    """Session-independent inputs needed to execute a ResearchJob."""

    ticker: str
    user_id: uuid.UUID


async def start_research_job(
    research_job_id: uuid.UUID,
    *,
    session_factory: Callable[[], AsyncSession],
) -> ResearchJobExecutionContext | None:
    """Commit startup and return session-independent execution inputs.

    Returns:
        The job's ticker and user ID, or None for a missing or terminal job or a
        concurrent terminal transition.

    Raises:
        ValueError: An active job uses a workflow other than
            `financial_memo/v2`, has no pinned SEC retrieval configuration, or
            requires a retired SEC parser; its failure is committed before the
            error is raised.
    """
    async with session_factory() as session:
        job = await crud_jobs.ResearchJobRepository(session).get_by_id_internal(
            research_job_id
        )
    if job is None:
        logger.error("Research job %s not found.", research_job_id)
        return None
    if job.status in models.Status.TERMINAL:
        logger.info(
            "Research job %s is terminal (%s); skipping execution.",
            research_job_id,
            job.status,
        )
        return None
    failure = _unsupported_job_reason(job)
    if failure is not None:
        await _commit_job_transition(
            session_factory,
            lambda jobs: jobs.fail_unsupported_workflow(research_job_id, failure),
        )
        raise ValueError(failure)
    started = await _commit_job_transition(
        session_factory,
        lambda jobs: jobs.start(
            research_job_id, worker_parser=job.required_parser_version
        ),
    )
    if not started:
        return None
    return ResearchJobExecutionContext(ticker=job.ticker, user_id=job.user_id)


def _unsupported_job_reason(job: models.ResearchJob) -> str | None:
    """Explain why a legacy job cannot execute, checking its workflow first."""
    if job.workflow_version != models.EXECUTABLE_WORKFLOW_VERSION:
        return (
            f"Unsupported ResearchJob workflow {job.workflow_version!r}; "
            "unfinished legacy jobs require explicit migration or a new submission"
        )
    if job.sec_retrieval_configuration_id is None:
        return (
            f"ResearchJob {job.id} has no pinned SEC retrieval "
            "configuration (unconfigured legacy job); submit a new ResearchJob"
        )
    if job.required_parser_version is not None:
        try:
            policies.worker_parser_version(job.required_parser_version)
        except policies.RetiredSecParserError as error:
            return f"ResearchJob {job.id} cannot run: {error}"
    return None


@dataclass(frozen=True)
class SecResearchPreparation:
    """Detached packet and committed assessment set for later owned access."""

    packet: retrieval.PublishedEvidencePacket
    assessment_set: contracts.CompleteAssessmentSet


async def prepare_sec_research(
    research_job_id: uuid.UUID, context: ResearchJobExecutionContext
) -> SecResearchPreparation:
    """Prepare SEC evidence and await its durable Complete Assessment Set."""
    packet = await packets.prepare_evidence_packet(research_job_id, context.user_id)
    # Resolve selection before returning so its errors remain preparation failures.
    _ = packet.selected_evidence
    assessment_set = await qa_assessment_set.prepare_question_assessment_set(
        packet=packet,
        context=inputs.ResearchJobContext(
            research_job_id=research_job_id,
            owner_user_id=context.user_id,
            ticker=context.ticker,
            packet_id=packet.id,
        ),
        session_factory=async_session_factory,
    )
    return SecResearchPreparation(packet=packet, assessment_set=assessment_set)


async def _await_branches(
    financial: asyncio.Task[
        financial_analysis_sets.FinancialAnalysisSet
        | financial_acquisitions.FinancialUnavailable
    ],
    sec: asyncio.Task[SecResearchPreparation],
) -> tuple[
    financial_analysis_sets.FinancialAnalysisSet
    | financial_acquisitions.FinancialUnavailable,
    SecResearchPreparation,
]:
    """Await both preparation branches as one lifetime.

    When either branch fails or the caller is cancelled, cancel the unfinished
    branch and wait for both to stop before the error propagates.
    """
    try:
        return await asyncio.gather(financial, sec)
    finally:
        for task in (financial, sec):
            if not task.done():
                task.cancel()
        await asyncio.gather(financial, sec, return_exceptions=True)


def _has_usable_evidence(
    financial_set: financial_analysis_sets.FinancialAnalysisSet
    | financial_acquisitions.FinancialUnavailable,
    assessment_set: contracts.CompleteAssessmentSet,
) -> bool:
    """Report whether a Financial Analysis Set or a Cited Passage supports a memo."""
    return not isinstance(
        financial_set, financial_acquisitions.FinancialUnavailable
    ) or any(item.passages for item in assessment_set.assessments)


def _preparation_failure(
    research_job_id: uuid.UUID, error: BaseException, sec: asyncio.Task[object]
) -> Callable[[lifecycle.ResearchJobLifecycle], Awaitable[bool]]:
    """Return the transition that fails the job for a preparation error.

    An error the SEC branch raised takes its cause from the job's SEC job.
    """
    if _raised_by(sec, error):
        return lambda jobs: jobs.fail_sec_preparation(research_job_id, error)
    return lambda jobs: jobs.fail_preparation(research_job_id, error)


def _raised_by(task: asyncio.Task[object], error: BaseException) -> bool:
    """Report whether a finished preparation branch raised this error."""
    return task.done() and not task.cancelled() and task.exception() is error


async def _commit_job_transition(
    session_factory: Callable[[], AsyncSession],
    transition: Callable[[lifecycle.ResearchJobLifecycle], Awaitable[bool]],
) -> bool:
    """Commit one ResearchJob transition in its own short transaction.

    Returns:
        Whether the transition changed the job.
    """
    async with session_factory() as session, session.begin():
        return await transition(lifecycle.ResearchJobLifecycle(session))
