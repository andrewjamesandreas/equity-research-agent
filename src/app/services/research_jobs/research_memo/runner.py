"""Run one fenced memo attempt around a bounded writer call.

ResearchMemoRunner claims the run, calls the writer once with the saved input
and configuration, and commits the success or failure under the claim. It works
through the MemoRunStore and MemoWriterCall ports; SessionMemoRunStore
implements the store with short sessions. `delivery` supplies `write_memo` as
the writer call.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.exc import (
    DisconnectionError,
    InterfaceError,
    OperationalError,
    TimeoutError as DatabaseTimeoutError,
)

from app.services import async_cleanup
from app.services.research_jobs.question_assessment import citations
from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
)
from app.services.research_jobs.research_memo.execution_limits import (
    MemoExecutionCancelled,
    MemoExecutionError,
)
from app.services.research_jobs.research_memo.inputs import MemoInput
from app.services.research_jobs.research_memo.runs import (
    ActiveMemoClaim,
    EligibleMemoWork,
    MemoClaim,
    MemoClaimResult,
    MemoExecutionDiagnostics,
    MemoFailureOutcome,
    MemoPersistenceUnavailableError,
    MemoPublication,
    ResearchMemoFailure,
    SavedMemoSuccess,
    SavedResearchMemoRun,
    TerminalMemoJob,
)
from app.services.research_jobs.research_memo.writer import MemoWriterResult
from database.crud import claims
from database.crud.research_memo import memo_interruptions, research_memos

logger = logging.getLogger(__name__)

FAILURE_CLEANUP_SECONDS = 5.0


type ResearchMemoOutcome = SavedMemoSuccess | MemoFailureOutcome


class MemoWriterCall(Protocol):
    """One bounded call over the original saved input and configuration."""

    async def __call__(
        self,
        *,
        inputs: MemoInput,
        configuration: MemoConfiguration,
    ) -> MemoWriterResult: ...


class MemoRunStore(Protocol):
    """Short committed memo transactions; returned objects hold no sessions."""

    async def claim(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        assessment_set_id: UUID,
        *,
        observed_claim: MemoClaim | None = None,
    ) -> MemoClaimResult: ...

    async def publish(
        self,
        work: EligibleMemoWork,
        result: MemoWriterResult,
        execution: MemoExecutionDiagnostics,
    ) -> SavedResearchMemoRun: ...

    async def record_failure(
        self,
        work: EligibleMemoWork,
        failure: ResearchMemoFailure,
        execution: MemoExecutionDiagnostics,
    ) -> SavedResearchMemoRun: ...


@dataclass
class _MemoAttempt:
    """One claimed attempt; ``result`` is set once the writer returns."""

    work: EligibleMemoWork
    started_at: datetime
    result: MemoWriterResult | None = None

    def usage(self) -> dict[str, JsonValue]:
        """Return the writer's usage, or no requests before it returns."""
        return {"requests": 0} if self.result is None else self.result.model_usage

    def diagnostics(self, usage: dict[str, JsonValue]) -> MemoExecutionDiagnostics:
        return MemoExecutionDiagnostics(
            started_at=self.started_at,
            completed_at=datetime.now(timezone.utc),
            model_usage=usage,
        )


class ResearchMemoRunner:
    """Own one bounded memo attempt and cancellable waits for another worker.

    Store operations close their transactions before returning. Expected writer
    and publication availability failures produce memo outcomes; cancellation,
    terminal jobs, lost claims, ownership and corrupt-state errors propagate.
    """

    def __init__(self, store: MemoRunStore, writer: MemoWriterCall) -> None:
        self._store = store
        self._writer = writer

    async def run(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        assessment_set_id: UUID,
    ) -> ResearchMemoOutcome:
        """Reuse success, observe contention, or execute with the original pins."""
        claimed = await self._claim_when_free(
            research_job_id, user_id, batch_id, assessment_set_id
        )
        if not isinstance(claimed, EligibleMemoWork):
            return _reused_outcome(claimed)
        attempt = _MemoAttempt(claimed, started_at=datetime.now(timezone.utc))
        try:
            return SavedMemoSuccess(await self._attempt(attempt))
        # ClaimLostError and ResearchJobInactiveError pass through unrecorded.
        except (MemoExecutionError, MemoExecutionCancelled) as error:
            failure, usage = error.failure, error.model_usage
            cancelled = error if isinstance(error, asyncio.CancelledError) else None
        except asyncio.CancelledError as error:
            failure, usage = _cancelled_failure(error), attempt.usage()
            cancelled = error
        return await self._record_failure(attempt, failure, usage, cancelled)

    async def _claim_when_free(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        assessment_set_id: UUID,
    ) -> EligibleMemoWork | SavedMemoSuccess | MemoFailureOutcome | TerminalMemoJob:
        """Claim the run, polling while another worker holds a live claim."""
        work = await self._store.claim(
            research_job_id, user_id, batch_id, assessment_set_id
        )
        while isinstance(work, ActiveMemoClaim):
            remaining = (
                work.claim.expires_at - datetime.now(timezone.utc)
            ).total_seconds()
            await asyncio.sleep(max(0, min(1, remaining)))
            work = await self._store.claim(
                research_job_id,
                user_id,
                batch_id,
                assessment_set_id,
                observed_claim=work.claim,
            )
        return work

    async def _attempt(self, attempt: _MemoAttempt) -> SavedResearchMemoRun:
        """Call the writer with the saved pins, then publish its result."""
        run = attempt.work.run
        attempt.result = await self._writer(
            inputs=run.inputs, configuration=run.configuration
        )
        return await self._publish(
            attempt.work, attempt.result, attempt.diagnostics(attempt.usage())
        )

    async def _publish(
        self,
        work: EligibleMemoWork,
        result: MemoWriterResult,
        execution: MemoExecutionDiagnostics,
    ) -> SavedResearchMemoRun:
        try:
            return await self._store.publish(work, result, execution)
        except MemoPersistenceUnavailableError as error:
            raise MemoExecutionError(
                ResearchMemoFailure.from_error(
                    "publication_failure",
                    error,
                    "Memo result publication was unavailable.",
                ),
                result.model_usage,
            ) from error

    async def _record_failure(
        self,
        attempt: _MemoAttempt,
        failure: ResearchMemoFailure,
        usage: dict[str, JsonValue],
        cancelled: asyncio.CancelledError | None,
    ) -> ResearchMemoOutcome:
        """Save the failure despite repeated cancellation, then re-raise cancellation.

        A cancellation absorbed while saving outranks the attempt's own, and both
        outrank the save's outcome, including its errors.
        """
        cleanup = await async_cleanup.finish_despite_cancellation(
            asyncio.create_task(
                self._save_failure(attempt.work, failure, attempt.diagnostics(usage))
            )
        )
        cause = cleanup.interrupted or cancelled
        if cause is None:
            return cleanup.task.result()
        cleanup.task.exception()  # Observe a save error that cancellation supersedes.
        raise MemoExecutionCancelled(failure, usage) from cause

    async def _save_failure(
        self,
        work: EligibleMemoWork,
        failure: ResearchMemoFailure,
        execution: MemoExecutionDiagnostics,
    ) -> ResearchMemoOutcome:
        """Save the failure, or log and return it unrecorded when the save fails."""
        try:
            async with asyncio.timeout(FAILURE_CLEANUP_SECONDS):
                saved = await self._store.record_failure(work, failure, execution)
            # A cancelled/ambiguous publication may already have committed.
            if saved.status == "completed":
                return SavedMemoSuccess(saved)
            return MemoFailureOutcome(work.run.id, failure, True)
        except (MemoPersistenceUnavailableError, TimeoutError) as error:
            logger.warning(
                "Could not retain memo failure for run %s attempt %s: %s (failure=%s, usage=%s)",
                work.run.id,
                work.claim.attempt_id,
                type(error).__name__,
                failure.failure_type,
                execution.model_usage,
            )
            return MemoFailureOutcome(work.run.id, failure, False)


def _reused_outcome(
    work: SavedMemoSuccess | MemoFailureOutcome | TerminalMemoJob,
) -> ResearchMemoOutcome:
    """Return the saved outcome; a terminal job grants no outcome."""
    if isinstance(work, (SavedMemoSuccess, MemoFailureOutcome)):
        return work
    raise claims.ResearchJobInactiveError("Terminal ResearchJobs cannot generate memos")


def _cancelled_failure(error: asyncio.CancelledError) -> ResearchMemoFailure:
    return ResearchMemoFailure.from_error(
        "cancelled",
        error,
        "Memo execution was cancelled before publication completed.",
    )


class SessionMemoRunStore:
    """Commit claims and fenced outcomes in independent short sessions.

    The configuration factory pins a new run's writer. The repository applies
    final job transitions from the saved workflow version.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        configuration_factory: Callable[[], MemoConfiguration],
        financial_analysis_set_id: UUID | None = None,
        resume_token: UUID | None = None,
    ) -> None:
        self._sessions = sessions
        self._configuration_factory = configuration_factory
        self._financial_analysis_set_id = financial_analysis_set_id
        self._resume_token = resume_token

    def _repository(
        self, session: AsyncSession
    ) -> research_memos.ResearchMemoRepository:
        return research_memos.ResearchMemoRepository.for_session(
            session,
            self._sessions,
            supported_versions=citations.SUPPORTED_ASSESSMENT_VERSIONS,
        )

    @asynccontextmanager
    async def _transaction(
        self,
    ) -> AsyncIterator[research_memos.ResearchMemoRepository]:
        try:
            async with self._sessions() as session, session.begin():
                yield self._repository(session)
        except (
            DisconnectionError,
            InterfaceError,
            OperationalError,
            DatabaseTimeoutError,
        ) as error:
            raise MemoPersistenceUnavailableError(
                "Memo persistence transaction was unavailable"
            ) from error

    async def claim(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        assessment_set_id: UUID,
        *,
        observed_claim: MemoClaim | None = None,
    ) -> MemoClaimResult:
        """Recover original pins before consulting defaults and claim atomically.

        With an observed claim and a resume token, this polls once a second,
        without a session held between polls, until the observed delivery is no
        longer live.
        """
        if observed_claim is not None and self._resume_token is not None:
            # A redelivered task can wait for a live writer without repeatedly
            # rebuilding its entire saved evidence set under the job lock.
            while True:
                async with self._sessions() as session:
                    live = await memo_interruptions.MemoInterruptionRepository(
                        session
                    ).claimed_delivery_is_live(
                        research_job_id, self._resume_token, observed_claim.token
                    )
                if not live:
                    break
                await asyncio.sleep(1)
        async with self._transaction() as repository:
            work = await repository.ensure_and_claim_run(
                research_job_id,
                user_id,
                batch_id,
                assessment_set_id=assessment_set_id,
                financial_analysis_set_id=self._financial_analysis_set_id,
                configuration_factory=self._configuration_factory,
                observed_claim=observed_claim,
                resume_token=self._resume_token,
            )
            return work

    async def publish(
        self,
        work: EligibleMemoWork,
        result: MemoWriterResult,
        execution: MemoExecutionDiagnostics,
    ) -> SavedResearchMemoRun:
        """Validate output, then commit it with diagnostics and job completion.

        Validation runs before the transaction, so its errors precede a lost claim.
        """
        publication = MemoPublication.for_run(work.run, result.output)
        context = work.run.inputs.context
        async with self._transaction() as repository:
            return await repository.publish(
                context.research_job_id,
                context.owner_user_id,
                work.run.id,
                claim_token=work.claim.token,
                publication=publication,
                execution=execution,
            )

    async def record_failure(
        self,
        work: EligibleMemoWork,
        failure: ResearchMemoFailure,
        execution: MemoExecutionDiagnostics,
    ) -> SavedResearchMemoRun:
        """Commit fenced failure and any memo-final job failure, or reuse success."""
        context = work.run.inputs.context
        async with self._transaction() as repository:
            return await repository.record_failure(
                context.research_job_id,
                context.owner_user_id,
                work.run.id,
                claim_token=work.claim.token,
                failure=failure,
                execution=execution,
            )
