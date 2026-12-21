"""Prepare, execute and publish an owned packet's durable assessment set.

A new assessment batch snapshots the registered question-agent defaults, and
evaluation measures candidate snapshots built from the same defaults. An existing
batch recovers its own saved configuration instead. The set executor runs
unfinished questions in a bounded worker pool, each through the question runner,
and publishes only a complete set.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter
from pydantic_ai.models.openai import OpenAIChatModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents import settings as agent_settings
from app.external_apis.adapters import object_storage
from app.services import async_cleanup
from app.services.research_jobs.question_assessment.agent import (
    ValidatedQuestionCall,
    run_question_agent,
)
from app.services.research_jobs.question_assessment.citations import (
    ANSWER_FORMS,
    SPAN_SCHEMA_VERSION,
    SPAN_VALIDATOR_VERSION,
)
from app.services.research_jobs.question_assessment.configuration import (
    QUESTION_AGENT_INSTRUCTIONS,
    SIGNED_CHANGE_INSTRUCTIONS,
    AssessmentConfiguration,
    SPAN_IDS_CITATION,
    QuestionExecutionLimits,
)
from app.services.research_jobs.question_assessment.contracts import (
    CompleteAssessmentSet,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchBudgetOverrun,
    QuestionExecutionCancelled,
    QuestionExecutionFailure,
    QuestionWorkClaimedError,
    batch_failure_details,
    publication_failure,
)
from app.services.research_jobs.question_assessment.inputs import ResearchJobContext
from app.services.research_jobs.question_assessment.span_preparation import (
    prepare_question_span_input,
)
from app.services.research_jobs.question_assessment.store import (
    AssessmentBatchStore,
    QuestionRunStore,
    SessionAssessmentBatchStore,
    SessionQuestionRunStore,
)
from app.services.research_jobs.sec_evidence import retrieval
from database.crud import claims
from database.crud.question_assessment import question_assessments

logger = logging.getLogger(__name__)

FAILURE_CLEANUP_SECONDS = 5.0
FAILURE_DRAIN_SECONDS = 0.2


class QuestionAssessmentBatchExecutionError(RuntimeError):
    """A question failed; active calls settled and their durable results remain."""

    def __init__(
        self,
        question_id: str,
        *,
        failure_type: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.question_id = question_id
        self.failure_type = failure_type
        self.reason = reason
        message = f"Assessment batch failed while executing question {question_id}"
        if failure_type is not None and reason is not None:
            message += f" ({failure_type}: {reason})"
        super().__init__(message)


class QuestionAssessmentSetIncompleteError(RuntimeError):
    """The pinned batch still has work owned by another or future worker."""

    def __init__(self, question_ids: tuple[str, ...]) -> None:
        self.question_ids = question_ids
        if question_ids:
            detail = ", ".join(question_ids)
            message = (
                f"Assessment set is incomplete; questions remain unfinished: {detail}"
            )
        else:
            message = "Assessment set is incomplete and has not been published"
        super().__init__(message)


async def prepare_question_assessment_set(
    *,
    packet: retrieval.PublishedEvidencePacket,
    context: ResearchJobContext,
    session_factory: async_sessionmaker[AsyncSession],
) -> CompleteAssessmentSet:
    """Create or recover pinned work and await its committed complete publication.

    Batch creation serializes on the owned ResearchJob so concurrent deliveries
    recover saved settings before consulting current defaults. Live question
    claims cause cancellable waiting; expired claims are reclaimed by the runner.
    Each pass opens fresh short sessions, with none held during waiting or calls.

    Raises:
        PermissionError: The ResearchJob belongs to another user.
        ValueError: Packet, context, or retained assessment records differ.
        ResearchJobInactiveError: A terminal transition stops preparation.
        QuestionAssessmentBatchExecutionError: Question execution failed.
    """
    if (
        packet.research_job_id != context.research_job_id
        or packet.id != context.packet_id
        or context.assessment_batch_id is not None
        or context.question_execution_id is not None
        or context.attempt_id is not None
    ):
        raise ValueError("SEC preparation packet differs from ResearchJob context")

    async with session_factory() as session, session.begin():
        repository = question_assessments.QuestionAssessmentRepository(
            session, session_factory
        )
        batch = await repository.ensure_batch(
            context.research_job_id,
            context.owner_user_id,
            packet.id,
            configuration_factory=initial_configuration,
        )
        if batch.context.model_copy(update={"assessment_batch_id": None}) != context:
            raise ValueError("Assessment batch differs from ResearchJob context")

    executor = SecQuestionAssessmentSetExecutor(
        SessionAssessmentBatchStore(session_factory),
        SecQuestionAssessmentRunner(
            SessionQuestionRunStore(session_factory),
            object_storage.object_storage_from_settings(),
        ),
    )
    while True:
        try:
            return await executor.execute(
                context.research_job_id,
                context.owner_user_id,
                batch.id,
                max_concurrency=batch.configuration.execution_limits.max_concurrency,
            )
        except QuestionAssessmentSetIncompleteError:
            # Contention is unfinished preparation, not a ResearchJob failure.
            await wait_for_unfinished_set()


async def wait_for_unfinished_set() -> None:
    """Pause before rerunning a set whose unfinished questions another worker holds."""
    await asyncio.sleep(1)


def initial_configuration() -> AssessmentConfiguration:
    """Build a new-job snapshot from the registered defaults in agent settings.

    Existing jobs recover their own saved configuration, not these current
    defaults. Historical evaluation records retain their original configuration.
    """
    registered = agent_settings.AGENT_REGISTRY["sec_question"]
    model_settings = TypeAdapter(dict[str, JsonValue]).validate_python(
        registered.model.settings or {}
    )
    if registered.thinking is not agent_settings.AgentThinkingLevel.FALSE:
        model_settings["openai_reasoning_effort"] = registered.thinking.value
    return AssessmentConfiguration(
        configuration_id="sec-question-span-ids-signed-change",
        version="v1",
        citation=SPAN_IDS_CITATION,
        output_schema=ANSWER_FORMS[SPAN_SCHEMA_VERSION].schema,
        prompt="Assess the supplied SEC evidence question and its answer guidance.",
        instructions=f"{QUESTION_AGENT_INSTRUCTIONS}\n\n{SIGNED_CHANGE_INSTRUCTIONS}",
        model_alias=registered.model.model_name,
        provider_route=(
            "litellm/openai-chat"
            if isinstance(registered.model, OpenAIChatModel)
            else "litellm/openai"
        ),
        provider_capacity_policy_id="sec-question-provider/v1",
        model_settings=model_settings,
        schema_version=SPAN_SCHEMA_VERSION,
        validator_version=SPAN_VALIDATOR_VERSION,
        execution_limits=QuestionExecutionLimits(
            max_requests=3,
            max_input_tokens=96_000,
            max_output_tokens=registered.max_tokens,
            max_batch_requests=1_000,
            max_batch_input_tokens=4_000_000,
            max_batch_output_tokens=1_000_000,
            provider_retries=1,
            output_retries=registered.output_retries,
            timeout_seconds=600,
            max_concurrency=10,
        ),
    )


class _QuestionRunner(Protocol):
    async def run(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID, question_id: str
    ) -> question_assessments.CompletedQuestionAssessment: ...


@dataclass(frozen=True)
class _PoolOutcome:
    """The first question failure and the questions claimed by other workers."""

    first_failure: tuple[str, Exception] | None
    claimed_elsewhere: frozenset[str]


class SecQuestionAssessmentSetExecutor:
    """Execute unfinished questions under claims and publish only a complete set.

    The runner commits each question independently. A fixed worker pool limits
    provider calls, while recovery and set publication use their own sessions.
    """

    def __init__(
        self,
        batch_store: AssessmentBatchStore,
        question_runner: _QuestionRunner,
    ) -> None:
        self._batch_store = batch_store
        self._question_runner = question_runner

    async def execute(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        max_concurrency: int = 10,
    ) -> CompleteAssessmentSet:
        """Return the durable set after running only unfinished pinned questions.

        ``max_concurrency`` is an additional application cap. The recovered
        batch's saved limit remains authoritative when it is lower.

        On a question failure, workers stop assigning new questions and allow
        already active calls to settle. Each runner call commits successful
        results immediately; the original error is chained from a batch error.
        Active claims owned by other workers remain incomplete and can be
        recovered by a later invocation.

        Raises:
            ValueError: ``max_concurrency`` is not a positive integer.
            PermissionError: The ResearchJob is not owned by ``user_id``.
            QuestionAssessmentBatchExecutionError: A question execution failed.
            QuestionAssessmentSetIncompleteError: A live claim or unfinished
                question prevents complete publication.
        """
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer")

        recovered = await self._batch_store.recover_batch(
            research_job_id, user_id, batch_id
        )
        outcome = await self._run_unfinished_questions(
            research_job_id, user_id, batch_id, recovered, max_concurrency
        )
        if outcome.first_failure is not None:
            question_id, cause = outcome.first_failure
            if isinstance(cause, claims.ResearchJobInactiveError):
                raise cause
            failure_type, reason = batch_failure_details(cause)
            raise QuestionAssessmentBatchExecutionError(
                question_id, failure_type=failure_type, reason=reason
            ) from cause

        ready = await self._batch_store.publish(research_job_id, user_id, batch_id)
        if ready is not None:
            return ready

        current = await self._batch_store.recover_batch(
            research_job_id, user_id, batch_id
        )
        outstanding = current.outstanding_question_ids(outcome.claimed_elsewhere)
        if not outstanding:
            ready = await self._batch_store.publish(research_job_id, user_id, batch_id)
            if ready is not None:
                return ready
        raise QuestionAssessmentSetIncompleteError(outstanding)

    async def _run_unfinished_questions(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        recovered: question_assessments.RecoveredAssessmentBatch,
        max_concurrency: int,
    ) -> _PoolOutcome:
        """Run unfinished questions in a bounded worker pool until done or failed.

        Workers stop assigning new questions after the first failure and let
        active calls settle. A question claimed by another worker is recorded
        as claimed elsewhere rather than failed.
        """
        pinned_limit = recovered.batch.configuration.execution_limits.max_concurrency
        worker_count = min(
            max_concurrency, pinned_limit, len(recovered.unfinished_inputs)
        )
        unfinished = iter(recovered.unfinished_inputs)
        first_failure: tuple[str, Exception] | None = None
        claimed_elsewhere: set[str] = set(recovered.blocked_question_ids)
        stop_scheduling = False

        async def work_questions() -> None:
            nonlocal first_failure, stop_scheduling
            while not stop_scheduling:
                try:
                    question_input = next(unfinished)
                except StopIteration:
                    return

                question_id = question_input.question.question_id
                try:
                    await self._question_runner.run(
                        research_job_id, user_id, batch_id, question_id
                    )
                except (QuestionWorkClaimedError, claims.ClaimLostError):
                    # A superseded delivery waits for authoritative progress.
                    claimed_elsewhere.add(question_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if first_failure is None:
                        first_failure = (question_id, exc)
                    stop_scheduling = True
                    return

        async with asyncio.TaskGroup() as group:
            for _ in range(worker_count):
                group.create_task(work_questions())
        return _PoolOutcome(first_failure, frozenset(claimed_elsewhere))


@dataclass
class _Attempt:
    """One claimed attempt; ``call`` is set once the model returns a result."""

    claim: question_assessments.QuestionClaim
    started_at: datetime
    call: ValidatedQuestionCall | None = None


class SecQuestionAssessmentRunner:
    """Own one claimed question attempt; no store transaction spans the model call."""

    def __init__(
        self,
        store: QuestionRunStore,
        storage: object_storage.ObjectStorage,
        *,
        failure_cleanup_seconds: float = FAILURE_CLEANUP_SECONDS,
    ) -> None:
        self._store = store
        self._storage = storage
        self._failure_cleanup_seconds = failure_cleanup_seconds

    async def run(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
    ) -> question_assessments.CompletedQuestionAssessment:
        """Claim eligible work, then commit a validated result or fenced diagnostics.

        Empty evidence invokes no model. Existing completions are reused. Live
        claims block duplicate calls; failed or expired work permits a fresh claim
        while the ResearchJob remains active. Each model invocation uses its
        pinned limits, and the lease includes 30 seconds of publication grace.
        """
        claim = await self._store.claim_or_existing(
            research_job_id, user_id, batch_id, question_id
        )
        if isinstance(claim, question_assessments.CompletedQuestionAssessment):
            return claim
        attempt = _Attempt(claim, started_at=datetime.now(timezone.utc))
        try:
            completed = await self._assess(attempt)
        except (claims.ResearchJobInactiveError, claims.ClaimLostError):
            # Terminal jobs and stale tokens cannot receive failure diagnostics.
            raise
        except (Exception, asyncio.CancelledError) as exc:
            failure = publication_failure(
                exc,
                audit=attempt.call.audit if attempt.call else None,
                started_at=attempt.started_at,
                provider_route=claim.batch.configuration.provider_route,
            )
            cancelled = isinstance(exc, asyncio.CancelledError)
            try:
                await self._record_failure_within_deadline(claim, failure)
            except (claims.ClaimLostError, claims.ResearchJobInactiveError):
                # Cancellation outranks lost authority.
                if not cancelled:
                    raise
            if cancelled and not isinstance(exc, QuestionExecutionCancelled):
                raise QuestionExecutionCancelled(failure) from exc
            raise
        call = attempt.call
        if call is not None and call.audit.batch_budget_overrun_reason is not None:
            raise QuestionBatchBudgetOverrun(call.audit.batch_budget_overrun_reason)
        return completed

    async def _assess(
        self, attempt: _Attempt
    ) -> question_assessments.CompletedQuestionAssessment:
        """Commit an empty result, or call the model and commit its cited result."""
        claim = attempt.claim
        if not claim.input.evidence:
            return await self._store.complete_empty(claim)
        attempt.call = await run_question_agent(
            question_input=claim.input,
            context=claim.batch.context,
            configuration=claim.batch.configuration,
            prepared_input=await prepare_question_span_input(
                claim.input, self._store, self._storage
            ),
            batch_budget=self._store.batch_budget(claim),
        )
        return await self._store.complete_cited(claim, attempt.call)

    async def _record_failure_within_deadline(
        self,
        claim: question_assessments.QuestionClaim,
        failure: QuestionExecutionFailure,
    ) -> None:
        """Save diagnostics within the cleanup deadline, despite cancellation.

        Cancellation absorbed while saving is re-raised. Lost authority is raised
        only when the save finished in time and no cancellation arrived.
        """
        cleanup = await async_cleanup.finish_despite_cancellation(
            asyncio.create_task(self._record_failure_best_effort(claim, failure)),
            deadline_seconds=self._failure_cleanup_seconds,
            drain_seconds=FAILURE_DRAIN_SECONDS,
        )
        if cleanup.timed_out:
            logger.warning(
                "Failure diagnostics for question execution %s exceeded cleanup deadline",
                claim.execution_id,
            )
        if cleanup.interrupted is not None:
            raise cleanup.interrupted
        if not cleanup.timed_out:
            cleanup.task.result()

    async def _record_failure_best_effort(
        self,
        claim: question_assessments.QuestionClaim,
        failure: QuestionExecutionFailure,
    ) -> None:
        """Try to save failure diagnostics, logging and dropping storage errors.

        Raises:
            ClaimLostError: Another attempt owns the question.
            ResearchJobInactiveError: The ResearchJob is terminal.
        """
        try:
            async with asyncio.timeout(self._failure_cleanup_seconds):
                await self._store.record_failure(claim, failure)
        except (claims.ClaimLostError, claims.ResearchJobInactiveError):
            # The caller must distinguish lost authority from execution failure.
            raise
        except Exception as cleanup_error:
            logger.warning(
                "Could not retain failure for question execution %s (%s)",
                claim.execution_id,
                type(cleanup_error).__name__,
            )
