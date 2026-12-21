"""Persist question assessment batches and their question executions.

This module is the persistence boundary for one aggregate: an assessment batch
and the question executions run against it. The caller owns the transaction.
Every write serialises on the ResearchJob row lock and re-checks the batch's
pinned snapshots in the same transaction, so those checks stay here (see
"What a repository checks" in docs/database-design.md).

``QuestionAssessmentRepository`` lists its methods in lifecycle order. The
services below live in ``app/services/research_jobs/question_assessment``:

- Batch pinning (``ensure_batch``): ``assessment_set.py``.
- Claim, completion, failure and single-question reads: ``SessionQuestionRunStore``
  in ``store.py``.
- Batch budgets (``reserve_batch_request``, ``reconcile_batch_request``):
  ``SessionQuestionBatchBudget`` in ``store.py``.
- Whole-batch reads (``recover_batch``, ``get_complete_assessments``):
  ``SessionAssessmentBatchStore`` in ``store.py``,
  ``database/crud/question_assessment/question_assessment_sets.py`` and
  ``research_memo/request.py``.

Private helpers follow the public method that first calls them. Helpers that
several groups share close the class, and module helpers follow it.
"""

from dataclasses import dataclass
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, assert_never
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
    EmptyEvidenceAssessment,
    QuestionAssessment as CitedQuestionAssessment,
    assess_empty_evidence,
)
from app.services.research_jobs.question_assessment.citations import (
    canonical_assessment_content,
    validate_cited_assessment,
)
from app.services.research_jobs.question_assessment.execution_records import (
    AssessmentOrigin,
    EmptyEvidenceCompletion,
    ExecutionOutcome,
    FailedExecution,
    ModelCompletion,
    QuestionBatchBudgetExceeded,
    QuestionBatchRequestReservation,
    QuestionExecutionFailure,
    QuestionExecutionStatus,
    QuestionModelAttempt,
    SuccessfulQuestionExecution,
    count_output_retries,
    count_provider_retries,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
)
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from database.crud.claims import ClaimLostError, ResearchJobInactiveError
from database.research_jobs.models import ResearchJob, Status
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.crud.documents.sec_question_inputs import (
    AuthoritativeQuestionInputs,
    QuestionAssessmentInputRepository,
)
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionBatchBudgetReservation,
    QuestionCitedPassage,
    QuestionEvidenceFinding,
    QuestionExecution,
    QuestionExecutionAttempt,
    QuestionFindingPassage,
)

if TYPE_CHECKING:
    from app.services.research_jobs.sec_evidence.retrieval import (
        PublishedEvidencePacket,
    )


@dataclass(frozen=True)
class PinnedAssessmentBatch:
    """Detached batch recovered from durable snapshots."""

    id: UUID
    context: ResearchJobContext
    question_set: QuestionSet
    configuration: AssessmentConfiguration
    configuration_digest: str


@dataclass(frozen=True)
class QuestionExecutionRecord:
    """Detached finished question execution with its exact input and outcome."""

    id: UUID
    attempt_id: UUID
    context: ResearchJobContext
    input: QuestionAssessmentInput
    origin: AssessmentOrigin
    outcome: ExecutionOutcome

    @property
    def status(self) -> QuestionExecutionStatus:
        """Return the lifecycle status that the outcome stores."""
        match self.outcome:
            case ModelCompletion() | EmptyEvidenceCompletion():
                return QuestionExecutionStatus.COMPLETED
            case FailedExecution():
                return QuestionExecutionStatus.FAILED
            case _:
                assert_never(self.outcome)

    @property
    def model_call(self) -> SuccessfulQuestionExecution | None:
        """Return a model completion's call audit, or None for any other outcome."""
        if isinstance(self.outcome, ModelCompletion):
            return self.outcome.call
        return None


@dataclass(frozen=True)
class QuestionClaim:
    """Detached claim and verified inputs, committed before provider work."""

    token: UUID
    execution_id: UUID
    attempt_id: UUID
    started_at: datetime
    expires_at: datetime
    batch: PinnedAssessmentBatch
    input: QuestionAssessmentInput

    @property
    def question_id(self) -> str:
        """Return the pinned question identity owned by this claim."""
        return self.input.question.question_id


@dataclass(frozen=True)
class CompletedQuestionAssessment:
    """Application-identified assessment with its separate execution outcome."""

    id: UUID
    execution: QuestionExecutionRecord
    result: EmptyEvidenceAssessment | CitedQuestionAssessment


@dataclass(frozen=True)
class RecoveredAssessmentBatch:
    """Pinned batch and ordered reusable outputs and eligible unfinished inputs."""

    batch: PinnedAssessmentBatch
    completed: tuple[CompletedQuestionAssessment, ...]
    unfinished_inputs: tuple[QuestionAssessmentInput, ...]
    blocked_question_ids: tuple[str, ...]

    def outstanding_question_ids(
        self, claimed_elsewhere: Collection[str] = ()
    ) -> tuple[str, ...]:
        """Return questions without a saved assessment, in Question Set order.

        Unfinished, blocked and ``claimed_elsewhere`` questions are outstanding
        unless this recovery already holds their completed assessment.
        """
        completed_ids = {
            item.execution.input.question.question_id for item in self.completed
        }
        outstanding_ids = {item.question.question_id for item in self.unfinished_inputs}
        outstanding_ids.update(self.blocked_question_ids)
        outstanding_ids.update(claimed_elsewhere)
        outstanding_ids.difference_update(completed_ids)
        return tuple(
            question.question_id
            for question in self.batch.question_set.questions
            if question.question_id in outstanding_ids
        )


class QuestionAssessmentRepository:
    """Authorize every read/write through ResearchJob ownership."""

    def __init__(
        self,
        session: AsyncSession,
        publication_sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        """Bind caller-owned transactions and the existing packet recovery seam."""
        self.session = session
        self._packets = SecEvidencePacketRepository(session, publication_sessions)
        self._inputs = QuestionAssessmentInputRepository(session, publication_sessions)

    # Batch pinning

    async def ensure_batch(
        self,
        research_job_id: UUID,
        user_id: UUID,
        packet_id: UUID,
        *,
        configuration: AssessmentConfiguration | None = None,
        configuration_factory: Callable[[], AssessmentConfiguration] | None = None,
    ) -> PinnedAssessmentBatch:
        """Create the selected batch once or recover its original configuration.

        Args:
            research_job_id: Job that must be active and owned by this user.
            user_id: Expected owner.
            packet_id: Expected authoritative published packet.
            configuration: Required for creation; if supplied on recovery it must match.
            configuration_factory: Alternative lazy defaults for creation only.
                Called under the job lock after ruling out an existing batch.

        Raises:
            PermissionError: The job is not owned by this user.
            ValueError: Job is terminal, packet differs, or configuration conflicts.
        """
        if configuration is not None and configuration_factory is not None:
            raise ValueError("Supply assessment configuration or a factory, not both")
        job = await self._owned_job(research_job_id, user_id, for_write=True)
        packet = await self._configured_packet(research_job_id, user_id, packet_id)
        existing = await self._existing_batch(research_job_id, packet_id)
        if existing is not None:
            self._require_pinned_configuration(existing, configuration)
            return existing
        row = self._new_batch_row(
            job,
            packet,
            self._new_batch_configuration(configuration, configuration_factory),
        )
        async with self.session.begin_nested():
            self.session.add(row)
            await self.session.flush()
        return self._batch(row)

    async def _configured_packet(
        self, research_job_id: UUID, user_id: UUID, packet_id: UUID
    ) -> "PublishedEvidencePacket":
        """Load the job's authoritative packet when it is the expected configured one.

        Raises:
            ValueError: The packet is missing, different or has no configuration.
        """
        packet = await self._packets.get_for_research_job(research_job_id, user_id)
        if (
            packet is None
            or packet.id != packet_id
            or packet.configuration_record_id is None
        ):
            raise ValueError("Assessment requires the authoritative configured packet")
        return packet

    async def _existing_batch(
        self, research_job_id: UUID, packet_id: UUID
    ) -> PinnedAssessmentBatch | None:
        """Load the job's verified batch for this packet, or None.

        Raises:
            ValueError: The stored batch differs from its job context or packet.
        """
        row = await self.session.scalar(
            select(QuestionAssessmentBatch)
            .where(
                QuestionAssessmentBatch.research_job_id == research_job_id,
                QuestionAssessmentBatch.packet_id == packet_id,
            )
            .execution_options(populate_existing=True)
        )
        return (
            await self._require_batch(research_job_id, row.id)
            if row is not None
            else None
        )

    @staticmethod
    def _require_pinned_configuration(
        batch: PinnedAssessmentBatch, configuration: AssessmentConfiguration | None
    ) -> None:
        """Require any supplied configuration to equal the batch's pinned one.

        Raises:
            ValueError: The supplied configuration differs from the pin.
        """
        if configuration is not None and (
            batch.configuration
            != AssessmentConfiguration.model_validate(
                configuration.model_dump(mode="json")
            )
        ):
            raise ValueError("Assessment batch configuration is already pinned")

    @staticmethod
    def _new_batch_configuration(
        configuration: AssessmentConfiguration | None,
        configuration_factory: Callable[[], AssessmentConfiguration] | None,
    ) -> AssessmentConfiguration:
        """Validate the supplied or factory-built configuration for a new batch.

        Raises:
            ValueError: No configuration is available, or it lacks pinned budgets
                or a pinned provider capacity policy.
        """
        if configuration is None and configuration_factory is not None:
            configuration = configuration_factory()
        if configuration is None:
            raise ValueError("New assessment batch requires a configuration")
        configuration = AssessmentConfiguration.model_validate(
            configuration.model_dump(mode="json")
        )
        if not configuration.has_bounded_execution_limits:
            raise ValueError(
                "New assessment batches require explicitly pinned request and token budgets"
            )
        if configuration.provider_capacity_policy_id is None:
            raise ValueError(
                "New assessment batches require a pinned provider capacity policy identity"
            )
        return configuration

    @staticmethod
    def _new_batch_row(
        job: ResearchJob,
        packet: "PublishedEvidencePacket",
        configuration: AssessmentConfiguration,
    ) -> QuestionAssessmentBatch:
        """Build a batch row pinning the packet's question set and the configuration."""
        batch_id = uuid4()
        context = ResearchJobContext(
            research_job_id=job.id,
            owner_user_id=job.user_id,
            ticker=job.ticker,
            packet_id=packet.id,
            assessment_batch_id=batch_id,
        )
        return QuestionAssessmentBatch(
            id=batch_id,
            research_job_id=job.id,
            packet_id=packet.id,
            question_set_digest=packet.question_set.content_digest,
            question_set_snapshot=packet.question_set.model_dump(mode="json"),
            configuration_digest=configuration.content_digest,
            configuration_snapshot=configuration.model_dump(mode="json"),
            run_context=context.model_dump(mode="json"),
        )

    # Claim

    async def claim_question(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID, question_id: str
    ) -> QuestionClaim | None:
        """Claim eligible work atomically; commit before using the detached input.

        A lease covers the pinned whole-run timeout plus 30 seconds for publication.
        Running unexpired claims and completions are ineligible. Failed, expired
        and historical unclaimed unfinished records permit a fresh attempt.
        """
        await self._owned_job(research_job_id, user_id, for_write=True)
        batch, question_input = await self._require_question_input(
            research_job_id, user_id, batch_id, question_id
        )
        row = await self._question_execution(batch_id, question_id)
        now = await self._now()
        if row is None:
            row = _new_execution(batch_id, question_id, question_input)
            self.session.add(row)
        else:
            self._require_saved_input(row, batch, question_input)
            if row.status == QuestionExecutionStatus.COMPLETED or _holds_live_claim(
                row, now
            ):
                return None
            await self._expire_abandoned_attempt(row, now)
        claim = _new_claim(row, batch, question_input, now)
        _start_attempt(row, claim)
        await self.session.flush()
        self.session.add(_running_attempt(claim))
        await self.session.flush()
        return claim

    def _require_saved_input(
        self,
        row: QuestionExecution,
        batch: PinnedAssessmentBatch,
        question_input: QuestionAssessmentInput,
    ) -> None:
        """Require a stored execution to match the authoritative question input.

        Raises:
            ValueError: The stored execution is inconsistent or differs.
        """
        if self._execution_input(row, batch) != question_input:
            raise ValueError("Stored execution differs from authoritative input")

    async def _expire_abandoned_attempt(
        self, row: QuestionExecution, now: datetime
    ) -> None:
        """Mark a running row's lapsed claimed attempt expired before a reclaim.

        Failed work and historical unclaimed rows have no attempt to expire.
        """
        if row.claim_token is None or row.status != QuestionExecutionStatus.RUNNING:
            return
        attempt = await self._retained_attempt(row)
        attempt.status = "expired"
        attempt.finished_at = now

    # Batch budgets

    async def reserve_batch_request(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
        *,
        claim_token: UUID,
        reservation_id: UUID,
        input_tokens: int,
        output_tokens: int,
    ) -> QuestionBatchRequestReservation:
        """Atomically reserve request and token capacity before provider dispatch."""
        if type(input_tokens) is not int or input_tokens < 0:
            raise ValueError("Reserved input tokens must be a nonnegative integer")
        if type(output_tokens) is not int or output_tokens < 1:
            raise ValueError("Reserved output tokens must be a positive integer")

        await self._owned_job(research_job_id, user_id, for_write=True)
        await self._require_batch(research_job_id, batch_id)
        execution = await self._require_claim(batch_id, question_id, claim_token)
        batch = await self._locked_batch(batch_id)
        if not batch.configuration.has_bounded_execution_limits:
            raise ValueError("Pinned batch request and token budgets are unavailable")
        limits = batch.configuration.execution_limits
        batch_budgets = limits.pinned_batch_budgets()

        requests_used, input_used, output_used = await self._batch_budget_usage(
            batch_id
        )
        if requests_used >= batch_budgets.max_requests:
            raise QuestionBatchBudgetExceeded(
                "Pinned assessment batch request budget is exhausted: "
                f"{requests_used} of {batch_budgets.max_requests} provider requests "
                "have been reserved."
            )
        if input_used + input_tokens > batch_budgets.max_input_tokens:
            raise QuestionBatchBudgetExceeded(
                "Pinned assessment batch input-token budget is exhausted: "
                f"the next request estimates {input_tokens} input tokens, with "
                f"{input_used} of {batch_budgets.max_input_tokens} already used or "
                "reserved. Evidence was not truncated."
            )
        output_available = batch_budgets.max_output_tokens - output_used
        if output_available < 1:
            raise QuestionBatchBudgetExceeded(
                "Pinned assessment batch output-token budget is exhausted: "
                f"{output_used} of {batch_budgets.max_output_tokens} output tokens "
                "are already used or reserved."
            )
        reserved_output_tokens = min(output_tokens, output_available)
        self.session.add(
            QuestionBatchBudgetReservation(
                id=reservation_id,
                batch_id=batch_id,
                execution_id=execution.id,
                question_execution_attempt_id=execution.attempt_id,
                reserved_input_tokens=input_tokens,
                reserved_output_tokens=reserved_output_tokens,
            )
        )
        await self.session.flush()
        return QuestionBatchRequestReservation(
            reservation_id=reservation_id,
            max_output_tokens=reserved_output_tokens,
        )

    async def _locked_batch(self, batch_id: UUID) -> PinnedAssessmentBatch:
        """Lock the batch row so budget checks and reconciliation serialize.

        Raises:
            ValueError: The batch is missing or its stored identities disagree.
        """
        row = await self.session.scalar(
            select(QuestionAssessmentBatch)
            .where(QuestionAssessmentBatch.id == batch_id)
            .with_for_update()
        )
        if row is None:
            raise ValueError("Assessment batch does not exist")
        return self._batch(row)

    async def _batch_budget_usage(self, batch_id: UUID) -> tuple[int, int, int]:
        """Sum durable request reservations using reported usage when available."""
        usage = (
            await self.session.execute(
                select(
                    func.count(QuestionBatchBudgetReservation.id),
                    func.coalesce(
                        func.sum(
                            func.coalesce(
                                QuestionBatchBudgetReservation.actual_input_tokens,
                                QuestionBatchBudgetReservation.reserved_input_tokens,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            func.coalesce(
                                QuestionBatchBudgetReservation.actual_output_tokens,
                                QuestionBatchBudgetReservation.reserved_output_tokens,
                            )
                        ),
                        0,
                    ),
                ).where(QuestionBatchBudgetReservation.batch_id == batch_id)
            )
        ).one()
        return int(usage[0]), int(usage[1]), int(usage[2])

    async def reconcile_batch_request(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
        *,
        claim_token: UUID,
        reservation_id: UUID,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> str | None:
        """Reconcile reported usage and identify any limit crossed by this request."""
        _validate_reported_tokens(input_tokens, output_tokens)
        await self._owned_job(research_job_id, user_id, for_write=True)
        await self._require_batch(research_job_id, batch_id)
        execution = await self._require_claim(batch_id, question_id, claim_token)
        batch = await self._locked_batch(batch_id)
        budgets = batch.configuration.execution_limits.pinned_batch_budgets()
        reservation = await self._locked_attempt_reservation(
            batch_id, reservation_id, execution
        )
        await self._record_reported_usage_once(reservation, input_tokens, output_tokens)
        _, input_used, output_used = await self._batch_budget_usage(batch_id)
        return _budget_crossing(
            "input",
            used=input_used,
            actual=input_tokens,
            reserved=reservation.reserved_input_tokens,
            limit=budgets.max_input_tokens,
        ) or _budget_crossing(
            "output",
            used=output_used,
            actual=output_tokens,
            reserved=reservation.reserved_output_tokens,
            limit=budgets.max_output_tokens,
        )

    async def _locked_attempt_reservation(
        self, batch_id: UUID, reservation_id: UUID, execution: QuestionExecution
    ) -> QuestionBatchBudgetReservation:
        """Lock a batch reservation made by the execution's current attempt.

        Raises:
            ValueError: The reservation is missing or belongs to another attempt.
        """
        reservation = await self.session.scalar(
            select(QuestionBatchBudgetReservation)
            .where(
                QuestionBatchBudgetReservation.id == reservation_id,
                QuestionBatchBudgetReservation.batch_id == batch_id,
            )
            .with_for_update()
        )
        if (
            reservation is None
            or reservation.execution_id != execution.id
            or reservation.question_execution_attempt_id != execution.attempt_id
        ):
            raise ValueError("Budget reservation does not belong to the active attempt")
        return reservation

    async def _record_reported_usage_once(
        self,
        reservation: QuestionBatchBudgetReservation,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        """Record reported usage on first reconciliation; accept identical repeats.

        Raises:
            ValueError: The reservation was already reconciled with other usage.
        """
        if reservation.reconciled_at is not None:
            if (
                reservation.actual_input_tokens != input_tokens
                or reservation.actual_output_tokens != output_tokens
            ):
                raise ValueError("Budget reservation was reconciled with other usage")
            return
        reservation.actual_input_tokens = input_tokens
        reservation.actual_output_tokens = output_tokens
        reservation.reconciled_at = await self._now()
        await self.session.flush()

    # Completion and failure

    async def complete_cited_question(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
        *,
        claim_token: UUID,
        assessment: CitedQuestionAssessment,
        audit: SuccessfulQuestionExecution,
    ) -> CompletedQuestionAssessment:
        """Publish one resolved proposal, successful audit and source links atomically.

        The caller commits the transaction and has already checked the result with
        ``validate_cited_publication``. Matching retries may have newly resolved
        output UUIDs, but retain the original stored identities. Different content,
        input, configuration or call audit cannot replace a completed question.

        Args:
            research_job_id: Active ResearchJob whose packet supplies the evidence.
            user_id: Expected job owner.
            batch_id: Selected batch retaining the assessment configuration.
            question_id: Question in the pinned Question Set.
            claim_token: Token of the current attempt, including matching retries.
            assessment: Resolved result carrying its original input context.
            audit: Accepted proposal and successful call evidence under the pinned config.

        Returns:
            The durable result, retaining original identities for matching retries.

        Raises:
            PermissionError: The job is not owned by this user.
            ValueError: Terminal job, mismatched pins, an execution without a model
                origin, or conflicting completion.
        """
        await self._owned_job(research_job_id, user_id, for_write=True)
        batch, question_input = await self._require_question_input(
            research_job_id, user_id, batch_id, question_id
        )
        assessment = CitedQuestionAssessment.model_validate(assessment.model_dump())
        audit = SuccessfulQuestionExecution.model_validate(audit.model_dump())
        execution = await self._require_claim(
            batch_id, question_id, claim_token, allow_completed=True
        )
        if execution.origin != AssessmentOrigin.MODEL:
            raise ValueError("Only a model execution can publish a cited assessment")
        existing = await self._verified_existing_completion(
            batch, question_input, execution
        )
        if existing is not None:
            _require_matching_cited_retry(existing, question_input, assessment, audit)
            return existing
        result = assessment.model_copy(
            update={"context": ResearchJobContext.model_validate(execution.run_context)}
        )
        await self._require_claim(batch_id, question_id, claim_token)
        async with self.session.begin_nested():
            _write_columns(execution, _outcome_columns(ModelCompletion(call=audit)))
            await self._finish_attempt(execution, "completed")
            await self.session.flush()
            await self._save_cited_assessment(execution, result)
        return CompletedQuestionAssessment(
            result.assessment_id, self._execution(execution, batch), result
        )

    async def _verified_existing_completion(
        self,
        batch: PinnedAssessmentBatch,
        question_input: QuestionAssessmentInput,
        row: QuestionExecution,
    ) -> CompletedQuestionAssessment | None:
        """Reuse fresh operation inputs while the current claim's job lock is held.

        The caller has just checked active ownership, reconstructed authoritative
        input and loaded the current claim. All writers take that same job lock;
        an independent completion cannot commit between these reads. Standalone
        public reads retain their READ COMMITTED refresh and source reconstruction.

        Returns:
            The claim's completed assessment, or None while it is unfinished.

        Raises:
            ValueError: Stored input, assessment or citations differ from the
                execution and its authoritative evidence.
        """
        saved, execution = self._verified_input_and_record(row, batch)
        if saved != question_input:
            raise ValueError(
                "Stored execution input differs from authoritative evidence"
            )
        assessment = await self._question_assessment(batch.id, row.question_id)
        return await self._verified_completion(assessment, execution, batch)

    async def _finish_attempt(
        self, row: QuestionExecution, status: str, *, failure_type: str | None = None
    ) -> None:
        attempt = await self._retained_attempt(row)
        attempt.status = status
        attempt.finished_at = await self._now()
        attempt.failure_type = failure_type
        attempt.attempts_snapshot = row.attempts_snapshot
        attempt.failure_snapshot = row.failure_snapshot

    async def _save_cited_assessment(
        self, execution: QuestionExecution, result: CitedQuestionAssessment
    ) -> None:
        """Insert a cited result with its passages, findings and their links.

        Each group is flushed before the next so that its foreign keys resolve.
        """
        self.session.add(
            QuestionAssessment(
                id=result.assessment_id,
                batch_id=execution.batch_id,
                question_id=execution.question_id,
                execution_id=execution.id,
                status=result.status,
                output_snapshot=result.model_dump(mode="json"),
            )
        )
        await self.session.flush()
        self.session.add_all(
            [
                QuestionCitedPassage(
                    id=item.passage_id,
                    assessment_id=result.assessment_id,
                    position=index,
                    packet_id=item.packet_id,
                    chunk_id=item.source.chunk_id,
                    chunking_operation_id=item.source.operation_id,
                    document_id=item.source.document_id,
                    snapshot=item.model_dump(mode="json"),
                )
                for index, item in enumerate(result.passages)
            ]
        )
        self.session.add_all(
            [
                QuestionEvidenceFinding(
                    id=item.finding_id,
                    assessment_id=result.assessment_id,
                    position=index,
                    snapshot=item.model_dump(mode="json"),
                )
                for index, item in enumerate(result.findings)
            ]
        )
        await self.session.flush()
        self.session.add_all(
            [
                QuestionFindingPassage(
                    finding_id=item.finding_id,
                    passage_id=passage_id,
                    assessment_id=result.assessment_id,
                    position=index,
                )
                for item in result.findings
                for index, passage_id in enumerate(item.passage_ids)
            ]
        )
        await self.session.flush()

    async def complete_empty_question(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
        *,
        claim_token: UUID,
        expected_input_digest: str | None = None,
    ) -> CompletedQuestionAssessment:
        """Atomically complete an owned empty question without invoking a model.

        Args:
            research_job_id: Active job whose packet supplies the input.
            user_id: Expected job owner.
            batch_id: The job's selected batch identity.
            question_id: Question in the batch's pinned Question Set.
            claim_token: Token of the current attempt, including matching retries.
            expected_input_digest: Optional assertion of a previously reconstructed input.

        Returns:
            The durable result, reusing identities for a matching repeated completion.

        Raises:
            PermissionError: The job is not owned by this user.
            ValueError: Terminal job, nonempty evidence, or conflicting batch/input/result.
        """
        await self._owned_job(research_job_id, user_id, for_write=True)
        batch, question_input = await self._require_question_input(
            research_job_id, user_id, batch_id, question_id
        )
        if (
            expected_input_digest is not None
            and expected_input_digest != question_input.content_digest
        ):
            raise ValueError("Question input digest conflicts with completion")
        result = assess_empty_evidence(question_input)
        execution = await self._require_claim(
            batch_id, question_id, claim_token, allow_completed=True
        )
        existing = await self._verified_existing_completion(
            batch, question_input, execution
        )
        if existing is not None:
            if existing.execution.input != question_input or existing.result != result:
                raise ValueError("Conflicting question assessment completion")
            return existing
        await self._require_claim(batch_id, question_id, claim_token)
        outcome = EmptyEvidenceCompletion.model_validate(
            {"started_at": execution.started_at, "completed_at": await self._now()}
        )
        assessment = QuestionAssessment(
            id=uuid4(),
            batch_id=batch_id,
            question_id=question_id,
            execution_id=execution.id,
            status=result.status,
            output_snapshot=result.model_dump(mode="json"),
        )
        async with self.session.begin_nested():
            _write_columns(execution, _outcome_columns(outcome))
            await self._finish_attempt(execution, "completed")
            await self.session.flush()
            self.session.add(assessment)
            await self.session.flush()
        return CompletedQuestionAssessment(
            assessment.id, self._execution(execution, batch), result
        )

    async def record_failed_question(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
        *,
        claim_token: UUID,
        failure: QuestionExecutionFailure,
    ) -> None:
        """Retain typed failure diagnostics only while this token owns the execution."""
        await self._owned_job(research_job_id, user_id, for_write=True)
        batch = await self._require_batch(research_job_id, batch_id)
        row = await self._require_claim(batch_id, question_id, claim_token)
        await self._validate_authoritative_input(self._execution_input(row, batch))
        if row.started_at is None:
            raise ValueError("Claimed question execution has no start timestamp")
        failure = QuestionExecutionFailure.model_validate(failure.model_dump())
        async with self.session.begin_nested():
            await self._reconcile_failed_response_usage(row, failure.attempts)
            _write_columns(row, _outcome_columns(FailedExecution(failure=failure)))
            await self._finish_attempt(
                row, "failed", failure_type=failure.error_type[:200]
            )
            await self.session.flush()

    async def _reconcile_failed_response_usage(
        self, row: QuestionExecution, attempts: tuple[QuestionModelAttempt, ...]
    ) -> None:
        """Retain known usage atomically with failure after interrupted reconciliation.

        The caller holds the ResearchJob lock and has verified the live claim.
        Reconciled reservations and requests without responses keep their charges.
        """
        responses = {
            attempt.attempt_id: attempt
            for attempt in attempts
            if attempt.outcome == "response"
        }
        if not responses:
            return
        reservations = await self.session.scalars(
            select(QuestionBatchBudgetReservation)
            .where(
                QuestionBatchBudgetReservation.batch_id == row.batch_id,
                QuestionBatchBudgetReservation.execution_id == row.id,
                QuestionBatchBudgetReservation.question_execution_attempt_id
                == row.attempt_id,
                QuestionBatchBudgetReservation.id.in_(responses),
                QuestionBatchBudgetReservation.reconciled_at.is_(None),
            )
            .with_for_update()
        )
        for reservation in reservations:
            usage = responses[reservation.id].usage or {}
            input_tokens = usage.get("input_tokens")
            output_tokens = usage.get("output_tokens")
            reservation.actual_input_tokens = (
                input_tokens if type(input_tokens) is int and input_tokens > 0 else None
            )
            reservation.actual_output_tokens = (
                output_tokens
                if type(output_tokens) is int and output_tokens > 0
                else None
            )
            reservation.reconciled_at = await self._now()

    # Single-question reads

    async def get_assessment(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID, question_id: str
    ) -> CompletedQuestionAssessment | None:
        """Read one owned immutable result together with its successful execution."""
        execution = await self._finished_execution(
            research_job_id, user_id, batch_id, question_id
        )
        row = await self._question_assessment(batch_id, question_id)
        if row is not None and (
            execution is None or execution.status != QuestionExecutionStatus.COMPLETED
        ):
            # A worker can commit between these reads under READ COMMITTED.
            # Publication atomically completes the immutable execution, so
            # refresh it before choosing the assessment's validation contract.
            execution = await self._finished_execution(
                research_job_id, user_id, batch_id, question_id
            )
        if (
            execution is not None
            and execution.status != QuestionExecutionStatus.COMPLETED
        ):
            if row is not None:
                raise ValueError("Failed question execution has a published assessment")
            return None
        batch = await self._require_batch(research_job_id, batch_id)
        return await self._verified_completion(row, execution, batch)

    async def _finished_execution(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID, question_id: str
    ) -> QuestionExecutionRecord | None:
        """Read a completed or failed execution, or None, checking it against sources.

        Raises:
            PermissionError: The job is not owned by this user.
            ValueError: Stored rows differ from the batch or authoritative evidence.
        """
        await self._owned_job(research_job_id, user_id)
        batch = await self._require_batch(research_job_id, batch_id)
        row = await self._question_execution(batch_id, question_id)
        if row is None:
            return None
        saved, execution = self._verified_input_and_record(row, batch)
        await self._validate_authoritative_input(saved)
        return execution

    # Whole-batch reads

    async def recover_batch(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> RecoveredAssessmentBatch:
        """Recover active owned work without loading configuration or calling models.

        Args:
            research_job_id: Pending or running job to recover.
            user_id: Expected job owner.
            batch_id: Explicit identity of its originally selected batch.
            supported_versions: Schema/validator version pairs the caller supports.
                This compatibility check never substitutes the saved versions.

        Returns:
            Completed assessments, eligible inputs and blocked question identities
            in Question Set order. Only live running claims are blocked;
            failed, expired and historical unclaimed work is eligible.
            Returned inputs are not claims. Commit before making provider calls.

        Raises:
            PermissionError: The job belongs to another user.
            ValueError: Terminal job or corrupt/incompatible retained records.
        """
        await self._owned_job(research_job_id, user_id, for_write=True)
        batch, authoritative = await self._supported_batch(
            research_job_id, user_id, batch_id, supported_versions=supported_versions
        )
        executions, assessments = await self._checked_rows(batch_id, batch)
        now = await self._now()
        completed, unfinished, blocked = self._classify_questions(
            batch, authoritative, executions, assessments, now
        )
        await self._validate_completed_citations(completed)
        return RecoveredAssessmentBatch(batch, completed, unfinished, blocked)

    async def _supported_batch(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> tuple[PinnedAssessmentBatch, AuthoritativeQuestionInputs]:
        """Pin the job's batch and its authoritative inputs at supported versions.

        The caller checks job ownership and takes any lock first.

        Raises:
            ValueError: Foreign batch, changed authoritative context or
                unsupported pinned versions.
        """
        batch, authoritative = await self._require_batch_with_inputs(
            research_job_id, user_id, batch_id
        )
        if (
            batch.configuration.schema_version,
            batch.configuration.validator_version,
        ) not in supported_versions:
            raise ValueError("Pinned assessment contract versions are unsupported")
        return batch, authoritative

    async def _checked_rows(
        self, batch_id: UUID, batch: PinnedAssessmentBatch
    ) -> tuple[dict[str, QuestionExecution], Sequence[QuestionAssessment]]:
        """Load the batch's executions by question and its assessments.

        Raises:
            ValueError: An execution is outside the pinned Question Set, or an
                assessment has no completed execution.
        """
        rows, assessments = await self._batch_rows(batch_id)
        executions = {row.question_id: row for row in rows}
        question_ids = {
            question.question_id for question in batch.question_set.questions
        }
        if not executions.keys() <= question_ids:
            raise ValueError(
                "Stored execution question is outside the pinned Question Set"
            )
        if any(
            row.question_id not in executions
            or executions[row.question_id].status != QuestionExecutionStatus.COMPLETED
            for row in assessments
        ):
            raise ValueError("Stored question assessment differs from its execution")
        return executions, assessments

    async def _batch_rows(
        self, batch_id: UUID
    ) -> tuple[Sequence[QuestionExecution], Sequence[QuestionAssessment]]:
        """Load the batch's executions, then its assessments, without checking them.

        The two reads are separate statements, so a completion can commit
        between them; each caller decides how to treat that.
        """
        executions = (
            await self.session.scalars(
                select(QuestionExecution)
                .where(QuestionExecution.batch_id == batch_id)
                .execution_options(populate_existing=True)
            )
        ).all()
        assessments = (
            await self.session.scalars(
                select(QuestionAssessment)
                .where(QuestionAssessment.batch_id == batch_id)
                .execution_options(populate_existing=True)
            )
        ).all()
        return executions, assessments

    def _classify_questions(
        self,
        batch: PinnedAssessmentBatch,
        authoritative: AuthoritativeQuestionInputs,
        executions: Mapping[str, QuestionExecution],
        assessments: Sequence[QuestionAssessment],
        now: datetime,
    ) -> tuple[
        tuple[CompletedQuestionAssessment, ...],
        tuple[QuestionAssessmentInput, ...],
        tuple[str, ...],
    ]:
        """Sort each question into completed, unfinished or blocked work.

        A question with no execution is unfinished. A live running claim is
        blocked; failed, expired and unclaimed work is unfinished. Each result
        keeps Question Set order, and no question appears in two of them, so
        ``RecoveredAssessmentBatch.outstanding_question_ids`` is exactly the
        unfinished and blocked questions.

        Raises:
            ValueError: A saved execution or assessment differs from its batch
                or from authoritative evidence.
        """
        input_by_question = {
            item.question.question_id: item for item in authoritative.inputs
        }
        assessment_by_question = {row.question_id: row for row in assessments}
        completed = []
        unfinished = []
        blocked = []
        for question in batch.question_set.questions:
            question_id = question.question_id
            authoritative_input = input_by_question[question_id]
            row = executions.get(question_id)
            if row is None:
                _validate_batch_input(authoritative_input, batch)
                unfinished.append(authoritative_input)
            elif row.status == QuestionExecutionStatus.COMPLETED:
                completed.append(
                    self._recovered_completion(
                        row,
                        assessment_by_question.get(question_id),
                        authoritative_input,
                        batch,
                    )
                )
            else:
                saved = self._unfinished_input(row, authoritative_input, batch)
                if _holds_live_claim(row, now):
                    blocked.append(question_id)
                else:
                    unfinished.append(saved)
        return tuple(completed), tuple(unfinished), tuple(blocked)

    def _recovered_completion(
        self,
        row: QuestionExecution,
        assessment_row: QuestionAssessment | None,
        authoritative_input: QuestionAssessmentInput,
        batch: PinnedAssessmentBatch,
    ) -> CompletedQuestionAssessment:
        """Validate a completed execution and its assessment for reuse.

        Raises:
            ValueError: The assessment is missing, or the execution differs from
                its batch or authoritative evidence.
        """
        if assessment_row is None:
            raise ValueError("Completed execution has no stored question assessment")
        execution = self._execution(row, batch)
        if execution.input != authoritative_input:
            raise ValueError(
                "Stored execution input differs from authoritative evidence"
            )
        return self._completed_assessment(
            assessment_row, execution, batch.configuration
        )

    def _unfinished_input(
        self,
        row: QuestionExecution,
        authoritative_input: QuestionAssessmentInput,
        batch: PinnedAssessmentBatch,
    ) -> QuestionAssessmentInput:
        """Validate an unfinished execution and return its saved input.

        Raises:
            ValueError: The execution differs from its batch or authoritative
                evidence, or a failure has invalid diagnostics.
        """
        _validate_stored_enums(row)
        saved = self._execution_input(row, batch)
        if (
            row.status == QuestionExecutionStatus.FAILED
            and row.failure_snapshot is not None
        ):
            self._execution(row, batch)
        if saved != authoritative_input:
            raise ValueError(
                "Stored execution input differs from authoritative evidence"
            )
        return saved

    async def get_complete_assessments(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> tuple[PinnedAssessmentBatch, tuple[CompletedQuestionAssessment, ...]] | None:
        """Validate a whole owned batch for publication or terminal audit reads.

        Returns:
            Pinned batch and validated results in Question Set order, or None
            when any pinned question has missing or unfinished work.

        Raises:
            PermissionError: The job belongs to another user.
            ValueError: Unknown questions, incompatible pins or corrupt records.
        """
        await self._owned_job(research_job_id, user_id)
        batch, authoritative = await self._supported_batch(
            research_job_id, user_id, batch_id, supported_versions=supported_versions
        )
        executions, assessments = await self._batch_rows(batch_id)
        _require_pinned_questions(batch, executions, assessments)
        if _has_unfinished_question(batch, executions):
            return None
        _require_one_assessment_per_question(batch, executions, assessments)
        completed = self._completed_in_order(
            batch, authoritative, executions, assessments
        )
        await self._validate_completed_citations(completed)
        return batch, completed

    def _completed_in_order(
        self,
        batch: PinnedAssessmentBatch,
        authoritative: AuthoritativeQuestionInputs,
        executions: Sequence[QuestionExecution],
        assessments: Sequence[QuestionAssessment],
    ) -> tuple[CompletedQuestionAssessment, ...]:
        """Validate every completed question in Question Set order.

        Raises:
            ValueError: An execution or assessment differs from its batch or
                from authoritative evidence.
        """
        input_by_question = {
            item.question.question_id: item for item in authoritative.inputs
        }
        execution_by_question = {row.question_id: row for row in executions}
        assessment_by_question = {row.question_id: row for row in assessments}
        return tuple(
            self._recovered_completion(
                execution_by_question[question.question_id],
                assessment_by_question[question.question_id],
                input_by_question[question.question_id],
                batch,
            )
            for question in batch.question_set.questions
        )

    # Shared core: ownership and pins

    async def _owned_job(
        self, research_job_id: UUID, user_id: UUID, *, for_write: bool = False
    ) -> ResearchJob:
        """Lock active owned jobs for writes so duplicate workers serialize."""
        statement = (
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id, ResearchJob.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        if for_write:
            statement = statement.with_for_update()
        job = await self.session.scalar(statement)
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        if for_write and job.status not in Status.ACTIVE:
            raise ResearchJobInactiveError(
                "Terminal ResearchJobs cannot receive assessments"
            )
        return job

    async def _batch_record(
        self, research_job_id: UUID, batch_id: UUID
    ) -> QuestionAssessmentBatch:
        """Reject unknown or foreign batch identities before recovering evidence."""
        row = await self.session.scalar(
            select(QuestionAssessmentBatch)
            .where(
                QuestionAssessmentBatch.id == batch_id,
                QuestionAssessmentBatch.research_job_id == research_job_id,
            )
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise ValueError("Assessment batch does not belong to this ResearchJob")
        return row

    async def _require_batch(
        self,
        research_job_id: UUID,
        batch_id: UUID,
        *,
        authoritative: AuthoritativeQuestionInputs | None = None,
    ) -> PinnedAssessmentBatch:
        """Require a batch belonging to the already-authorized job."""
        row = await self._batch_record(research_job_id, batch_id)
        batch = self._batch(row)
        if authoritative is None:
            job = await self.session.get(
                ResearchJob, research_job_id, populate_existing=True
            )
            if job is None:
                raise ValueError("Assessment ResearchJob is missing")
            context = ResearchJobContext(
                research_job_id=job.id,
                owner_user_id=job.user_id,
                ticker=job.ticker,
                packet_id=row.packet_id,
            )
            packet = await self._packets.get_for_research_job(
                research_job_id, job.user_id
            )
        else:
            context = authoritative.context
            packet = authoritative.packet
        if batch.context != context.model_copy(update={"assessment_batch_id": row.id}):
            raise ValueError(
                "Stored assessment batch differs from its ResearchJob context"
            )
        if (
            packet is None
            or packet.id != batch.context.packet_id
            or packet.question_set != batch.question_set
        ):
            raise ValueError(
                "Stored assessment batch differs from its authoritative packet"
            )
        return batch

    async def _require_batch_with_inputs(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        question_ids: tuple[str, ...] | None = None,
    ) -> tuple[PinnedAssessmentBatch, AuthoritativeQuestionInputs]:
        """Verify the batch against freshly rebuilt inputs, by default all of them.

        Raises:
            ValueError: Foreign batch, or it differs from the authoritative inputs.
        """
        await self._batch_record(research_job_id, batch_id)
        authoritative = await self._inputs.get_batch_for_research_job(
            research_job_id, user_id, question_ids=question_ids
        )
        batch = await self._require_batch(
            research_job_id, batch_id, authoritative=authoritative
        )
        return batch, authoritative

    async def _require_question_input(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        question_id: str,
    ) -> tuple[PinnedAssessmentBatch, QuestionAssessmentInput]:
        """Detach the verified batch and one question's authoritative input.

        Raises:
            ValueError: Foreign batch, or it differs from the authoritative input.
        """
        batch, authoritative = await self._require_batch_with_inputs(
            research_job_id, user_id, batch_id, question_ids=(question_id,)
        )
        question_input = authoritative.inputs[0]
        _validate_batch_input(question_input, batch)
        return batch, question_input

    # Shared core: question rows, claims and attempts

    async def _require_claim(
        self,
        batch_id: UUID,
        question_id: str,
        token: UUID,
        *,
        allow_completed: bool = False,
    ) -> QuestionExecution:
        row = await self._question_execution(batch_id, question_id)
        if row is None or row.claim_token != token:
            raise ClaimLostError("Question claim token no longer owns this work")
        if allow_completed and row.status == QuestionExecutionStatus.COMPLETED:
            return row
        if (
            row.status != QuestionExecutionStatus.RUNNING
            or row.claim_expires_at is None
            or row.claim_expires_at <= await self._now()
        ):
            raise ClaimLostError("Question claim is expired or no longer running")
        return row

    async def _question_execution(
        self, batch_id: UUID, question_id: str
    ) -> QuestionExecution | None:
        return await self.session.scalar(
            select(QuestionExecution)
            .where(
                QuestionExecution.batch_id == batch_id,
                QuestionExecution.question_id == question_id,
            )
            .execution_options(populate_existing=True)
        )

    async def _question_assessment(
        self, batch_id: UUID, question_id: str
    ) -> QuestionAssessment | None:
        return await self.session.scalar(
            select(QuestionAssessment)
            .where(
                QuestionAssessment.batch_id == batch_id,
                QuestionAssessment.question_id == question_id,
            )
            .execution_options(populate_existing=True)
        )

    async def _now(self) -> datetime:
        # Read after acquiring ownership locks; transaction-start time can be stale.
        now = await self.session.scalar(select(func.clock_timestamp()))
        if not isinstance(now, datetime):
            raise ValueError("Database clock is unavailable")
        return now

    async def _retained_attempt(
        self, row: QuestionExecution
    ) -> QuestionExecutionAttempt:
        """Load the attempt that the execution's current claim points at.

        Raises:
            ValueError: The claimed attempt was not retained.
        """
        attempt = await self.session.get(QuestionExecutionAttempt, row.attempt_id)
        if attempt is None:
            raise ValueError("Claim has no retained attempt")
        return attempt

    # Shared core: row verification

    def _batch(self, row: QuestionAssessmentBatch) -> PinnedAssessmentBatch:
        """Validate stored identities and content digests before detaching them."""
        configuration = AssessmentConfiguration.model_validate(
            row.configuration_snapshot
        )
        question_set = QuestionSet.model_validate(row.question_set_snapshot)
        context = ResearchJobContext.model_validate(row.run_context)
        if (
            configuration.content_digest != row.configuration_digest
            or row.configuration_snapshot.get("content_digest")
            != row.configuration_digest
            or question_set.content_digest != row.question_set_digest
            or row.question_set_snapshot.get("content_digest")
            != row.question_set_digest
            or (context.assessment_batch_id, context.research_job_id, context.packet_id)
            != (row.id, row.research_job_id, row.packet_id)
        ):
            raise ValueError("Stored assessment batch identities disagree")
        return PinnedAssessmentBatch(
            row.id, context, question_set, configuration, row.configuration_digest
        )

    def _execution(
        self, row: QuestionExecution, batch: PinnedAssessmentBatch
    ) -> QuestionExecutionRecord:
        """Validate saved input, durable identities and the stored outcome."""
        question_input = self._execution_input(row, batch)
        outcome = _stored_outcome(row, batch)
        if _stored_outcome_columns(row) != _outcome_columns(outcome):
            raise ValueError("Stored question execution differs from its outcome")
        return QuestionExecutionRecord(
            id=row.id,
            attempt_id=row.attempt_id,
            context=ResearchJobContext.model_validate(row.run_context),
            input=question_input,
            origin=AssessmentOrigin(row.origin),
            outcome=outcome,
        )

    def _execution_input(
        self, row: QuestionExecution, batch: PinnedAssessmentBatch
    ) -> QuestionAssessmentInput:
        """Verify saved input and execution identity for any lifecycle state."""
        question_input = QuestionAssessmentInput.model_validate(row.input_snapshot)
        _validate_batch_input(question_input, batch)
        context = ResearchJobContext.model_validate(row.run_context)
        if (
            row.input_digest != question_input.content_digest
            or row.input_snapshot.get("content_digest") != row.input_digest
            or row.question_id != question_input.question.question_id
            or context
            != batch.context.model_copy(
                update={"question_execution_id": row.id, "attempt_id": row.attempt_id}
            )
        ):
            raise ValueError("Stored question execution identities disagree")
        return question_input

    def _verified_input_and_record(
        self, row: QuestionExecution, batch: PinnedAssessmentBatch
    ) -> tuple[QuestionAssessmentInput, QuestionExecutionRecord | None]:
        """Verify saved input, and the record once completed or failed, else None.

        Raises:
            ValueError: Stored identities or the stored outcome disagree.
        """
        if (
            row.status != QuestionExecutionStatus.COMPLETED
            and row.failure_snapshot is None
        ):
            return self._execution_input(row, batch), None
        execution = self._execution(row, batch)
        return execution.input, execution

    async def _validate_authoritative_input(
        self, question_input: QuestionAssessmentInput
    ) -> None:
        """Check a batch-verified saved input against its authoritative reconstruction."""
        context = question_input.context
        authoritative = await self._inputs.get_for_research_job(
            context.research_job_id,
            context.owner_user_id,
            question_input.question.question_id,
            expected_packet_id=context.packet_id,
        )
        if question_input != authoritative:
            raise ValueError(
                "Stored execution input differs from authoritative evidence"
            )

    @staticmethod
    def _completed_assessment(
        row: QuestionAssessment,
        execution: QuestionExecutionRecord,
        configuration: AssessmentConfiguration,
    ) -> CompletedQuestionAssessment:
        """Validate one saved result against its already-authoritative execution."""
        result: CitedQuestionAssessment | EmptyEvidenceAssessment
        match execution.outcome:
            case ModelCompletion(call=call):
                result = CitedQuestionAssessment.model_validate(row.output_snapshot)
                if row.id != result.assessment_id:
                    raise ValueError("Stored assessment identities disagree")
                validate_cited_assessment(
                    question_input=execution.input,
                    assessment=result,
                    proposal=call.proposal,
                    expected_context=execution.context,
                    configuration=configuration,
                    prepared_citation=call.prepared_citation,
                    passage_ref_mapping=call.passage_ref_mapping,
                )
            case EmptyEvidenceCompletion():
                result = EmptyEvidenceAssessment.model_validate(row.output_snapshot)
                if result != assess_empty_evidence(execution.input):
                    raise ValueError(
                        "Stored deterministic assessment differs from its execution"
                    )
            case FailedExecution():
                raise ValueError("Failed question execution has a published assessment")
            case _:
                assert_never(execution.outcome)
        if row.execution_id != execution.id or row.status != result.status:
            raise ValueError("Stored question assessment differs from its execution")
        return CompletedQuestionAssessment(row.id, execution, result)

    async def _verified_completion(
        self,
        assessment: QuestionAssessment | None,
        execution: QuestionExecutionRecord | None,
        batch: PinnedAssessmentBatch,
    ) -> CompletedQuestionAssessment | None:
        """Verify an execution, its assessment and citations; None if neither exists.

        Raises:
            ValueError: Only one exists, or the assessment differs from the execution.
        """
        if execution is None:
            if assessment is not None:
                raise ValueError(
                    "Stored question assessment differs from its execution"
                )
            return None
        if assessment is None:
            raise ValueError("Completed execution has no stored question assessment")
        completed = self._completed_assessment(
            assessment, execution, batch.configuration
        )
        if isinstance(completed.result, CitedQuestionAssessment):
            await self._validate_citations((completed.result,))
        return completed

    # Shared core: citations

    async def _validate_completed_citations(
        self, completed: Sequence[CompletedQuestionAssessment]
    ) -> None:
        """Validate the citation rows of every cited completion in one bulk read."""
        await self._validate_citations(
            tuple(
                item.result
                for item in completed
                if isinstance(item.result, CitedQuestionAssessment)
            )
        )

    async def _validate_citations(
        self, results: tuple[CitedQuestionAssessment, ...]
    ) -> None:
        """Read citation children once for this operation, preserving every check."""
        if not results:
            return
        assessment_ids = tuple(result.assessment_id for result in results)
        passages = (
            await self.session.scalars(
                select(QuestionCitedPassage)
                .where(QuestionCitedPassage.assessment_id.in_(assessment_ids))
                .order_by(
                    QuestionCitedPassage.assessment_id, QuestionCitedPassage.position
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        findings = (
            await self.session.scalars(
                select(QuestionEvidenceFinding)
                .where(QuestionEvidenceFinding.assessment_id.in_(assessment_ids))
                .order_by(
                    QuestionEvidenceFinding.assessment_id,
                    QuestionEvidenceFinding.position,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        links = (
            await self.session.scalars(
                select(QuestionFindingPassage)
                .where(QuestionFindingPassage.assessment_id.in_(assessment_ids))
                .execution_options(populate_existing=True)
            )
        ).all()
        for result in results:
            self._validate_citation_relationships(
                result,
                [row for row in passages if row.assessment_id == result.assessment_id],
                [row for row in findings if row.assessment_id == result.assessment_id],
                [row for row in links if row.assessment_id == result.assessment_id],
            )

    @staticmethod
    def _validate_citation_relationships(
        result: CitedQuestionAssessment,
        passages: Sequence[QuestionCitedPassage],
        findings: Sequence[QuestionEvidenceFinding],
        links: Sequence[QuestionFindingPassage],
    ) -> None:
        """Compare ordered snapshots and relational identities with accepted output."""
        if (
            [row.snapshot for row in passages]
            != [item.model_dump(mode="json") for item in result.passages]
            or [row.snapshot for row in findings]
            != [item.model_dump(mode="json") for item in result.findings]
            or [
                (
                    row.id,
                    row.position,
                    row.packet_id,
                    row.chunk_id,
                    row.chunking_operation_id,
                    row.document_id,
                )
                for row in passages
            ]
            != [
                (
                    item.passage_id,
                    index,
                    item.packet_id,
                    item.source.chunk_id,
                    item.source.operation_id,
                    item.source.document_id,
                )
                for index, item in enumerate(result.passages)
            ]
            or [(row.id, row.position) for row in findings]
            != [(item.finding_id, index) for index, item in enumerate(result.findings)]
            or {(row.finding_id, row.passage_id, row.position) for row in links}
            != {
                (item.finding_id, ref, index)
                for item in result.findings
                for index, ref in enumerate(item.passage_ids)
            }
        ):
            raise ValueError("Stored citation relationships differ from the assessment")


def _validate_batch_input(
    question_input: QuestionAssessmentInput, batch: PinnedAssessmentBatch
) -> None:
    """Require the pinned question, Question Set digest and pre-execution context.

    Raises:
        ValueError: The reconstructed or saved input differs from its batch.
    """
    if (
        question_input.question_set_digest != batch.question_set.content_digest
        or question_input.question_set_id != batch.question_set.set_id
        or question_input.question_set_version != batch.question_set.version
        or question_input.question not in batch.question_set.questions
        or question_input.context
        != batch.context.model_copy(update={"assessment_batch_id": None})
    ):
        raise ValueError("Question input differs from the pinned assessment batch")


def _new_execution(
    batch_id: UUID, question_id: str, question_input: QuestionAssessmentInput
) -> QuestionExecution:
    """Build an unclaimed execution whose origin follows the input's evidence."""
    return QuestionExecution(
        id=uuid4(),
        batch_id=batch_id,
        question_id=question_id,
        input_digest=question_input.content_digest,
        input_snapshot=question_input.model_dump(mode="json"),
        origin=(
            AssessmentOrigin.MODEL
            if question_input.evidence
            else AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE
        ),
    )


def _holds_live_claim(row: QuestionExecution, now: datetime) -> bool:
    """Return whether a running execution's claim has not yet expired."""
    return (
        row.status == QuestionExecutionStatus.RUNNING
        and row.claim_expires_at is not None
        and row.claim_expires_at > now
    )


def _new_claim(
    row: QuestionExecution,
    batch: PinnedAssessmentBatch,
    question_input: QuestionAssessmentInput,
    now: datetime,
) -> QuestionClaim:
    """Issue a fresh token, attempt identity and lease for the execution."""
    return QuestionClaim(
        token=uuid4(),
        execution_id=row.id,
        attempt_id=uuid4(),
        started_at=now,
        expires_at=now + _claim_duration(batch),
        batch=batch,
        input=question_input,
    )


def _claim_duration(batch: PinnedAssessmentBatch) -> timedelta:
    """Cover the pinned whole-run deadline and 30 seconds of publication grace."""
    return timedelta(seconds=batch.configuration.execution_limits.timeout_seconds + 30)


def _start_attempt(row: QuestionExecution, claim: QuestionClaim) -> None:
    """Hand the execution to the claim's running attempt and clear its prior outcome."""
    context = claim.batch.context.model_copy(
        update={
            "question_execution_id": claim.execution_id,
            "attempt_id": claim.attempt_id,
        }
    )
    row.attempt_id = claim.attempt_id
    row.run_context = context.model_dump(mode="json")
    _write_columns(
        row,
        {
            **_empty_outcome_columns(),
            "status": QuestionExecutionStatus.RUNNING,
            "started_at": claim.started_at,
        },
    )
    row.claim_token = claim.token
    row.claim_expires_at = claim.expires_at


def _running_attempt(claim: QuestionClaim) -> QuestionExecutionAttempt:
    """Build the retained attempt record for a newly issued claim."""
    return QuestionExecutionAttempt(
        id=claim.attempt_id,
        execution_id=claim.execution_id,
        token=claim.token,
        status="running",
        started_at=claim.started_at,
        expires_at=claim.expires_at,
    )


def _validate_reported_tokens(
    input_tokens: int | None, output_tokens: int | None
) -> None:
    """Require any provider-reported token count to be a nonnegative integer.

    Raises:
        ValueError: A reported count is negative or not an integer.
    """
    for name, value in (
        ("actual input tokens", input_tokens),
        ("actual output tokens", output_tokens),
    ):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{name.capitalize()} must be a nonnegative integer")


def _budget_crossing(
    dimension: str, *, used: int, actual: int | None, reserved: int, limit: int
) -> str | None:
    """Describe a batch token budget that this request's reported usage crossed.

    A request crosses the budget only when its reservation fitted and its
    reported usage did not. Unreported usage never crosses.
    """
    if actual is None:
        return None
    other_used = used - actual
    if other_used + reserved <= limit < other_used + actual:
        return (
            f"Provider-reported {dimension} usage crossed the pinned assessment batch "
            f"{dimension}-token budget of {limit}."
        )
    return None


def _require_matching_cited_retry(
    existing: CompletedQuestionAssessment,
    question_input: QuestionAssessmentInput,
    assessment: CitedQuestionAssessment,
    audit: SuccessfulQuestionExecution,
) -> None:
    """Require a retry to repeat the stored cited result, input and stored audit.

    Raises:
        ValueError: The stored completion differs from the retry.
    """
    if (
        not isinstance(existing.result, CitedQuestionAssessment)
        or existing.execution.input != question_input
        or canonical_assessment_content(existing.result)
        != canonical_assessment_content(assessment)
        or _outcome_columns(existing.execution.outcome)
        != _outcome_columns(ModelCompletion(call=audit))
    ):
        raise ValueError("Conflicting question assessment completion")


def _validate_stored_enums(row: QuestionExecution) -> None:
    """Require a known execution status and assessment origin.

    Raises:
        ValueError: The stored status or origin is not a known value.
    """
    QuestionExecutionStatus(row.status)
    AssessmentOrigin(row.origin)


def _require_pinned_questions(
    batch: PinnedAssessmentBatch,
    executions: Sequence[QuestionExecution],
    assessments: Sequence[QuestionAssessment],
) -> None:
    """Require every execution and assessment to name a pinned question.

    Raises:
        ValueError: A stored row is outside the pinned Question Set.
    """
    question_ids = {question.question_id for question in batch.question_set.questions}
    if any(row.question_id not in question_ids for row in (*executions, *assessments)):
        raise ValueError("Stored question is outside the pinned Question Set")


def _has_unfinished_question(
    batch: PinnedAssessmentBatch, executions: Sequence[QuestionExecution]
) -> bool:
    """Return whether any pinned question lacks a completed execution."""
    question_ids = {question.question_id for question in batch.question_set.questions}
    return len(executions) != len(question_ids) or any(
        row.status != QuestionExecutionStatus.COMPLETED for row in executions
    )


def _require_one_assessment_per_question(
    batch: PinnedAssessmentBatch,
    executions: Sequence[QuestionExecution],
    assessments: Sequence[QuestionAssessment],
) -> None:
    """Require exactly one execution and one assessment for each pinned question.

    Raises:
        ValueError: An assessment is missing or duplicated, or executions do not
            cover the pinned questions.
    """
    question_ids = {question.question_id for question in batch.question_set.questions}
    if (
        len(assessments) != len(question_ids)
        or {row.question_id for row in assessments} != question_ids
        or {row.question_id for row in executions} != question_ids
    ):
        raise ValueError("Completed batch has missing or duplicate assessments")


# Outcome columns, shared by claims, completions and row verification.


_OUTCOME_COLUMNS = (
    "status",
    "started_at",
    "completed_at",
    "model_messages",
    "model_usage",
    "provider_latency_ms",
    "proposal_snapshot",
    "prepared_citation_snapshot",
    "passage_ref_mapping",
    "attempts_snapshot",
    "failure_snapshot",
)
"""Columns of ``gold_question_executions`` that an execution's outcome decides."""


def _empty_outcome_columns() -> dict[str, object]:
    """Return every outcome column at its empty value: None, or no attempts."""
    return {**dict.fromkeys(_OUTCOME_COLUMNS), "attempts_snapshot": []}


def _outcome_columns(outcome: ExecutionOutcome) -> dict[str, object]:
    """Return every outcome column that saving ``outcome`` writes.

    Columns the outcome does not use are empty, and JSON columns hold JSON
    values. A model completion stores no retry counts, provider route, capacity
    policy or capacity wait. A failure stores zero latency as NULL, which a
    deterministic execution requires.
    """
    columns = _empty_outcome_columns()
    match outcome:
        case ModelCompletion(call=call):
            columns.update(
                status=QuestionExecutionStatus.COMPLETED,
                started_at=call.started_at,
                completed_at=call.completed_at,
                model_messages=list(call.model_messages),
                model_usage=call.model_usage,
                provider_latency_ms=call.provider_latency_ms,
                proposal_snapshot=call.proposal.model_dump(mode="json"),
                prepared_citation_snapshot=call.prepared_citation,
                passage_ref_mapping={
                    ref: list(ids) for ref, ids in call.passage_ref_mapping.items()
                },
                attempts_snapshot=_attempts_json(call.provider_attempts),
            )
        case EmptyEvidenceCompletion(started_at=started_at, completed_at=completed_at):
            columns.update(
                status=QuestionExecutionStatus.COMPLETED,
                started_at=started_at,
                completed_at=completed_at,
            )
        case FailedExecution(failure=failure):
            columns.update(
                status=QuestionExecutionStatus.FAILED,
                started_at=failure.started_at,
                completed_at=failure.completed_at,
                model_usage=failure.model_usage,
                provider_latency_ms=failure.provider_latency_ms or None,
                attempts_snapshot=_attempts_json(failure.attempts),
                failure_snapshot=failure.model_dump(mode="json"),
            )
        case _:
            assert_never(outcome)
    return columns


def _attempts_json(
    attempts: Sequence[QuestionModelAttempt],
) -> list[dict[str, JsonValue]]:
    return [attempt.model_dump(mode="json") for attempt in attempts]


def _write_columns(row: QuestionExecution, columns: Mapping[str, object]) -> None:
    """Set each named column of ``row`` to its value."""
    for name, value in columns.items():
        setattr(row, name, value)


def _stored_provider_attempts(
    row: QuestionExecution,
) -> tuple[QuestionModelAttempt, ...]:
    """Parse the saved provider attempts; validation errors propagate."""
    return tuple(
        QuestionModelAttempt.model_validate(item)
        for item in (row.attempts_snapshot or [])
    )


def _stored_outcome(
    row: QuestionExecution, batch: PinnedAssessmentBatch
) -> ExecutionOutcome:
    """Rebuild a finished row's outcome, choosing its shape by status and origin.

    Only the columns the shape is built from are read; the caller compares the
    rest with ``_outcome_columns``.

    Raises:
        ValueError: The row is unfinished, its status or origin is unknown, or
            the outcome it stores is invalid.
    """
    status = QuestionExecutionStatus(row.status)
    if status == QuestionExecutionStatus.FAILED:
        return FailedExecution.model_validate({"failure": row.failure_snapshot})
    if status != QuestionExecutionStatus.COMPLETED:
        raise ValueError("Stored question execution is unfinished")
    if AssessmentOrigin(row.origin) == AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE:
        return EmptyEvidenceCompletion.model_validate(
            {"started_at": row.started_at, "completed_at": row.completed_at}
        )
    attempts = _stored_provider_attempts(row)
    call = SuccessfulQuestionExecution.model_validate(
        {
            "configuration_digest": batch.configuration_digest,
            "proposal": row.proposal_snapshot,
            "prepared_citation": row.prepared_citation_snapshot,
            "passage_ref_mapping": row.passage_ref_mapping,
            "model_messages": row.model_messages,
            "model_usage": row.model_usage,
            "provider_attempts": attempts,
            "provider_retry_count": count_provider_retries(attempts),
            "output_retry_count": count_output_retries(attempts),
            "provider_latency_ms": row.provider_latency_ms,
            "started_at": row.started_at,
            "completed_at": row.completed_at,
        }
    )
    return ModelCompletion(call=call)


def _stored_outcome_columns(row: QuestionExecution) -> dict[str, object]:
    """Read the row's outcome columns in the form ``_outcome_columns`` writes them.

    Typed snapshots are parsed and dumped again, so one saved before its type
    gained a defaulted field still compares equal. A failure's zero latency
    reads as NULL: model failures saved before ``_outcome_columns`` stored zero.

    Raises:
        ValueError: A typed snapshot is invalid.
    """
    columns = {name: getattr(row, name) for name in _OUTCOME_COLUMNS}
    columns["attempts_snapshot"] = _attempts_json(_stored_provider_attempts(row))
    if row.proposal_snapshot is not None:
        columns["proposal_snapshot"] = ProposedSpanQuestionAssessment.model_validate(
            row.proposal_snapshot
        ).model_dump(mode="json")
    if row.failure_snapshot is not None:
        columns["failure_snapshot"] = QuestionExecutionFailure.model_validate(
            row.failure_snapshot
        ).model_dump(mode="json")
    if row.status == QuestionExecutionStatus.FAILED:
        columns["provider_latency_ms"] = row.provider_latency_ms or None
    return columns
