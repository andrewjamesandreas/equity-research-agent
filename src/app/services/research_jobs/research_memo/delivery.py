"""Deliver a ResearchJob's Research Memo from published or interrupted evidence.

A failure before the memo claim leaves the job resumable. After the claim, only
the runner's fenced transactions conclude the job.
"""

import asyncio
from functools import partial
import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment import (
    contracts,
    inputs as qa_inputs,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    new_run_configuration,
)
from app.services.research_jobs.research_memo.inputs import MemoWriter
from app.services.research_jobs.research_memo.request import session_sec_excerpts
from app.services.research_jobs.research_memo.runner import (
    ResearchMemoRunner,
    SessionMemoRunStore,
)
from app.services.research_jobs.research_memo.runs import MemoFailureOutcome
from app.services.research_jobs.research_memo.writer import write_memo
from database.crud import claims
from database.crud.research_memo import memo_interruptions

logger = logging.getLogger(__name__)

type Sessions = async_sessionmaker[AsyncSession]


async def deliver(
    assessment_set: contracts.AssessmentSetReference,
    financial_analysis_set_id: UUID | None,
    *,
    session_factory: Sessions,
) -> None:
    """Write the first memo from the evidence that preparation published."""
    batch_id = assessment_set.context.assessment_batch_id
    if batch_id is None:
        raise RuntimeError("Complete Assessment Set has no assessment batch")
    publications = memo_interruptions.MemoPublications(
        batch_id, assessment_set.id, financial_analysis_set_id
    )
    await _write_memo(
        assessment_set, financial_analysis_set_id, session_factory, publications
    )


async def resume(
    research_job_id: UUID, token: UUID, *, session_factory: Sessions
) -> None:
    """Use a fenced delivery to write a memo from the original evidence."""
    try:
        async with session_factory() as session:
            dispatch = await memo_interruptions.MemoInterruptionRepository(
                session
            ).read_dispatch(research_job_id, token)
            if dispatch is None:
                return
            user_id, ticker, packet_id, batch_id, set_id, financial_id = dispatch
            assessment_set = contracts.AssessmentSetReference(
                id=set_id,
                context=qa_inputs.ResearchJobContext(
                    research_job_id=research_job_id,
                    owner_user_id=user_id,
                    ticker=ticker,
                    packet_id=packet_id,
                    assessment_batch_id=batch_id,
                ),
            )
    except (Exception, asyncio.CancelledError):
        await _keep_resumable(session_factory, research_job_id, None, token)
        raise
    await _write_memo(
        assessment_set, financial_id, session_factory, None, resume_token=token
    )


async def _write_memo(
    assessment_set: contracts.AssessmentSetReference,
    financial_analysis_set_id: UUID | None,
    session_factory: Sessions,
    publications: memo_interruptions.MemoPublications | None,
    *,
    resume_token: UUID | None = None,
) -> None:
    """Run or recover the memo selected from durable owned publications.

    The available evidence selects a new run's writer: filings only without a
    Financial Analysis Set, and the evidence-coverage financial writer
    otherwise. Recovery uses the saved input/configuration rather than current
    defaults. A failure before the memo claim keeps the job resumable, then
    propagates.
    """
    context = assessment_set.context
    try:
        if context.assessment_batch_id is None:
            raise ValueError(
                "Published memo input requires an assessment batch identity"
            )
        if context.question_execution_id is not None or context.attempt_id is not None:
            raise ValueError("Published memo input must have batch-level context")
        store = SessionMemoRunStore(
            session_factory,
            financial_analysis_set_id=financial_analysis_set_id,
            configuration_factory=partial(
                new_run_configuration, _new_run_writer(financial_analysis_set_id)
            ),
            resume_token=resume_token,
        )
        writer = partial(
            write_memo, load_sec_excerpts=session_sec_excerpts(session_factory)
        )
        memo = await ResearchMemoRunner(store, writer).run(
            context.research_job_id,
            context.owner_user_id,
            context.assessment_batch_id,
            assessment_set.id,
        )
    except (
        claims.ClaimLostError,
        claims.ResearchJobInactiveError,
        memo_interruptions.MemoResumeUnavailable,
    ):
        return
    except (Exception, asyncio.CancelledError):
        await _keep_resumable(
            session_factory, context.research_job_id, publications, resume_token
        )
        raise
    if isinstance(memo, MemoFailureOutcome):
        # The outcome may describe an observed older attempt or unavailable
        # storage. Never replace the memo owner's fenced transition here.
        logger.warning(
            "ResearchJob %s memo run %s failed (failure=%s, recorded=%s)",
            context.research_job_id,
            memo.run_id,
            memo.failure.failure_type,
            memo.recorded,
        )


async def _keep_resumable(
    session_factory: Sessions,
    research_job_id: UUID,
    publications: memo_interruptions.MemoPublications | None,
    resume_token: UUID | None,
) -> None:
    """Keep the job resumable after a failure before the memo claim.

    A first delivery records an interruption for its publications. A resumed
    delivery returns to its interrupted state, so the job offers Resume again.
    The change commits after rollback; a recording error is logged so it cannot
    mask the original error.
    """
    reason = memo_interruptions.InterruptionReason.MEMO_START_FAILED
    try:
        async with session_factory() as session, session.begin():
            interruptions = memo_interruptions.MemoInterruptionRepository(session)
            if resume_token is None:
                await interruptions.record(
                    research_job_id, reason, publications=publications
                )
            else:
                await interruptions.clear_dispatch(
                    research_job_id, resume_token, reason
                )
    except Exception:
        logger.exception(
            "Could not %s for ResearchJob %s",
            "record memo interruption"
            if resume_token is None
            else "release memo resume delivery",
            research_job_id,
        )


def _new_run_writer(financial_analysis_set_id: UUID | None) -> MemoWriter:
    """Choose a new run's writer from the evidence the job published.

    A job with a Financial Analysis Set gets the financial writer; one without
    gets the filings-only writer. Recovery ignores this and keeps the saved writer.
    """
    if financial_analysis_set_id is None:
        return MemoWriter.FILINGS_ONLY
    return MemoWriter.FINANCIAL
