"""Short committed sessions for question claims, budgets, publication and recovery."""

from collections.abc import Collection, Mapping
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment.agent import ValidatedQuestionCall
from app.services.research_jobs.question_assessment.citations import (
    SUPPORTED_ASSESSMENT_VERSIONS,
    validate_cited_publication,
)
from app.services.research_jobs.question_assessment.contracts import (
    CompleteAssessmentSet,
)
from app.services.research_jobs.question_assessment.model_call import (
    QuestionBatchBudget,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchRequestReservation,
    QuestionExecutionFailure,
    QuestionWorkClaimedError,
)
from app.services.research_jobs.question_assessment.span_preparation import (
    FilingIdentity,
    FilingSourceStore,
)
from database.crud.documents import regulatory_filing_chunks, sec_filing_documents
from database.crud.question_assessment import (
    question_assessment_sets,
    question_assessments,
)

FAILURE_DB_STATEMENT_TIMEOUT_MS = 4000
FAILURE_DB_LOCK_TIMEOUT_MS = 2000


class QuestionRunStore(FilingSourceStore, Protocol):
    """Short committed question transactions; returned objects hold no sessions.

    Each write commits before it returns. Writes made with a stale claim token
    raise ``ClaimLostError``; writes to a terminal ResearchJob raise
    ``ResearchJobInactiveError``.
    """

    async def claim_or_existing(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID, question_id: str
    ) -> (
        question_assessments.QuestionClaim
        | question_assessments.CompletedQuestionAssessment
    ):
        """Commit a fresh claim, or return the question's completed assessment.

        Raises:
            QuestionWorkClaimedError: Another worker holds a live claim.
        """
        ...

    def batch_budget(
        self, claim: question_assessments.QuestionClaim
    ) -> QuestionBatchBudget:
        """Return the claimed batch's durable request budget."""
        ...

    async def complete_empty(
        self, claim: question_assessments.QuestionClaim
    ) -> question_assessments.CompletedQuestionAssessment:
        """Commit the model-free result for a question with no selected evidence."""
        ...

    async def complete_cited(
        self, claim: question_assessments.QuestionClaim, call: ValidatedQuestionCall
    ) -> question_assessments.CompletedQuestionAssessment:
        """Commit a validated cited assessment and its successful call audit."""
        ...

    async def record_failure(
        self,
        claim: question_assessments.QuestionClaim,
        failure: QuestionExecutionFailure,
    ) -> None:
        """Commit failure diagnostics under the claim."""
        ...


class AssessmentBatchStore(Protocol):
    async def recover_batch(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID
    ) -> question_assessments.RecoveredAssessmentBatch: ...

    async def publish(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID
    ) -> CompleteAssessmentSet | None: ...


def _claim_key(
    claim: question_assessments.QuestionClaim,
) -> tuple[UUID, UUID, UUID, str]:
    """Return the ResearchJob, owner, batch and question IDs a claim fences."""
    context = claim.batch.context
    return (
        context.research_job_id,
        context.owner_user_id,
        claim.batch.id,
        claim.question_id,
    )


class SessionQuestionBatchBudget:
    """Persist short budget transactions without holding a session for model I/O."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        claim: question_assessments.QuestionClaim,
    ) -> None:
        self._sessions = sessions
        self._claim = claim

    async def reserve_request(
        self, *, input_tokens: int, output_tokens: int
    ) -> QuestionBatchRequestReservation:
        async with self._sessions() as session:
            reservation = await question_assessments.QuestionAssessmentRepository(
                session, self._sessions
            ).reserve_batch_request(
                *_claim_key(self._claim),
                claim_token=self._claim.token,
                reservation_id=uuid4(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
            await session.commit()
            return reservation

    async def reconcile_request(
        self,
        reservation_id: UUID,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> str | None:
        async with self._sessions() as session:
            exceeded_reason = await question_assessments.QuestionAssessmentRepository(
                session, self._sessions
            ).reconcile_batch_request(
                *_claim_key(self._claim),
                claim_token=self._claim.token,
                reservation_id=reservation_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
            await session.commit()
        return exceeded_reason


class SessionQuestionRunStore:
    """Commit each runner operation in its own short session.

    The store owns commits; the repository only stages changes. Failure
    diagnostics bound PostgreSQL statements and lock waits so a blocked write
    gives up before the runner's cleanup deadline.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        failure_statement_timeout_ms: int = FAILURE_DB_STATEMENT_TIMEOUT_MS,
        failure_lock_timeout_ms: int = FAILURE_DB_LOCK_TIMEOUT_MS,
    ) -> None:
        self._sessions = sessions
        self._failure_statement_timeout_ms = failure_statement_timeout_ms
        self._failure_lock_timeout_ms = failure_lock_timeout_ms

    def _repository(
        self, session: AsyncSession
    ) -> question_assessments.QuestionAssessmentRepository:
        return question_assessments.QuestionAssessmentRepository(
            session, self._sessions
        )

    async def claim_or_existing(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID, question_id: str
    ) -> (
        question_assessments.QuestionClaim
        | question_assessments.CompletedQuestionAssessment
    ):
        key = (research_job_id, user_id, batch_id, question_id)
        async with self._sessions() as session:
            repository = self._repository(session)
            claim = await repository.claim_question(*key)
            if claim is None:
                existing = await repository.get_assessment(*key)
                if existing is not None:
                    return existing
                raise QuestionWorkClaimedError("Question has an active worker claim")
            await session.commit()
        return claim

    def batch_budget(
        self, claim: question_assessments.QuestionClaim
    ) -> SessionQuestionBatchBudget:
        """Return the claimed batch's budget, reserved in its own short sessions."""
        return SessionQuestionBatchBudget(self._sessions, claim)

    async def complete_empty(
        self, claim: question_assessments.QuestionClaim
    ) -> question_assessments.CompletedQuestionAssessment:
        async with self._sessions() as session:
            completed = await self._repository(session).complete_empty_question(
                *_claim_key(claim),
                claim_token=claim.token,
                expected_input_digest=claim.input.content_digest,
            )
            await session.commit()
        return completed

    async def complete_cited(
        self, claim: question_assessments.QuestionClaim, call: ValidatedQuestionCall
    ) -> question_assessments.CompletedQuestionAssessment:
        """Check a cited assessment against its claim, then commit it and its audit."""
        validate_cited_publication(
            question_input=claim.input,
            configuration=claim.batch.configuration,
            assessment=call.assessment,
            audit=call.audit,
        )
        async with self._sessions() as session:
            completed = await self._repository(session).complete_cited_question(
                *_claim_key(claim),
                claim_token=claim.token,
                assessment=call.assessment,
                audit=call.audit,
            )
            await session.commit()
        return completed

    async def record_failure(
        self,
        claim: question_assessments.QuestionClaim,
        failure: QuestionExecutionFailure,
    ) -> None:
        """Commit failure diagnostics with short statement and lock timeouts."""
        async with self._sessions() as session:
            await self._set_short_failure_timeouts(session)
            await self._repository(session).record_failed_question(
                *_claim_key(claim),
                claim_token=claim.token,
                failure=failure,
            )
            await session.commit()

    async def _set_short_failure_timeouts(self, session: AsyncSession) -> None:
        """Bound PostgreSQL statements and lock waits for this transaction."""
        await session.execute(
            text(
                "SELECT set_config('statement_timeout', :statement, true), "
                "set_config('lock_timeout', :lock, true)"
            ),
            {
                "statement": f"{self._failure_statement_timeout_ms}ms",
                "lock": f"{self._failure_lock_timeout_ms}ms",
            },
        )

    async def load_saved_citation_spans(
        self, chunk_ids: Collection[str]
    ) -> Mapping[str, JsonValue]:
        """Return each chunk's saved citation spans JSON, or None, by chunk ID."""
        async with self._sessions() as session:
            chunks = regulatory_filing_chunks.RegulatoryFilingChunkRepository(session)
            return await chunks.get_citation_spans(chunk_ids)

    async def load_filing_identities(
        self, document_ids: Collection[int]
    ) -> Mapping[int, FilingIdentity]:
        """Return the saved filing identities found for the given document IDs."""
        async with self._sessions() as session:
            rows = await sec_filing_documents.SecFilingDocumentRepository(
                session
            ).get_by_ids(document_ids)
        return {
            row.id: FilingIdentity(row.object_key, row.content_sha256, row.form_type)
            for row in rows
        }


class SessionAssessmentBatchStore:
    """Open independent short sessions for recovery and publication operations."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def recover_batch(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID
    ) -> question_assessments.RecoveredAssessmentBatch:
        async with self._sessions() as session:
            return await question_assessments.QuestionAssessmentRepository(
                session, self._sessions
            ).recover_batch(
                research_job_id,
                user_id,
                batch_id,
                supported_versions=SUPPORTED_ASSESSMENT_VERSIONS,
            )

    async def publish(
        self, research_job_id: UUID, user_id: UUID, batch_id: UUID
    ) -> CompleteAssessmentSet | None:
        async with self._sessions() as session:
            assessments = question_assessments.QuestionAssessmentRepository(
                session, self._sessions
            )
            ready = await question_assessment_sets.QuestionAssessmentSetRepository(
                session, assessments
            ).publish(
                research_job_id,
                user_id,
                batch_id,
                supported_versions=SUPPORTED_ASSESSMENT_VERSIONS,
            )
            if ready is not None:
                await session.commit()
            return ready
