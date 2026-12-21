"""Claims, attempts, question runners and embedding outcomes for persistence tests."""

from collections.abc import Collection, Mapping, Sequence
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment.assessment_set import (
    SecQuestionAssessmentRunner,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionFailure,
    QuestionExecutionStatus,
)
from app.services.research_jobs.question_assessment.store import SessionQuestionRunStore
from app.services.documents.regulatory_filings.policies import EmbeddingPolicy
from app.external_apis.adapters.object_storage import object_storage_from_settings
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.question_assessment.models import (
    QuestionExecution,
    QuestionExecutionAttempt,
)
from database.research_memo.models import ResearchMemoAttempt, ResearchMemoRun


def session_question_runner(
    sessions: async_sessionmaker[AsyncSession],
) -> SecQuestionAssessmentRunner:
    """Compose the production runner over a test session factory."""
    return SecQuestionAssessmentRunner(
        SessionQuestionRunStore(sessions), object_storage_from_settings()
    )


async def completion_token(
    repository: QuestionAssessmentRepository,
    job_id: UUID,
    user_id: UUID,
    batch_id: UUID,
    question_id: str,
) -> UUID:
    """Reuse this test's token for duplicate publication, otherwise acquire it."""
    attempts = await question_attempts(repository.session, batch_id, question_id)
    if attempts and attempts[-1].token is not None:
        return attempts[-1].token
    claim = await repository.claim_question(job_id, user_id, batch_id, question_id)
    if claim is None:
        raise ValueError("Test question cannot be claimed")
    return claim.token


async def question_attempts(
    session: AsyncSession, batch_id: UUID, question_id: str
) -> list[QuestionExecutionAttempt]:
    """Read a question's retained attempts in start order, fresh from the database."""
    return list(
        await session.scalars(
            select(QuestionExecutionAttempt)
            .join(
                QuestionExecution,
                QuestionExecution.id == QuestionExecutionAttempt.execution_id,
            )
            .where(
                QuestionExecution.batch_id == batch_id,
                QuestionExecution.question_id == question_id,
            )
            .order_by(QuestionExecutionAttempt.started_at, QuestionExecutionAttempt.id)
            .execution_options(populate_existing=True)
        )
    )


async def recorded_failure(
    session: AsyncSession, batch_id: UUID, question_id: str
) -> QuestionExecutionFailure | None:
    """Read a question's saved failure diagnostics, or None unless it failed.

    No repository method returns failure diagnostics, so this reads the row.
    """
    row = await session.scalar(
        select(QuestionExecution)
        .where(
            QuestionExecution.batch_id == batch_id,
            QuestionExecution.question_id == question_id,
        )
        .execution_options(populate_existing=True)
    )
    if row is None or row.status != QuestionExecutionStatus.FAILED:
        return None
    return QuestionExecutionFailure.model_validate(row.failure_snapshot)


async def memo_attempts(
    session: AsyncSession, run_id: UUID
) -> list[ResearchMemoAttempt]:
    """Read a memo run's retained attempts in order, fresh from the database."""
    return list(
        await session.scalars(
            select(ResearchMemoAttempt)
            .where(ResearchMemoAttempt.run_id == run_id)
            .order_by(ResearchMemoAttempt.attempt_number)
            .execution_options(populate_existing=True)
        )
    )


async def complete_embeddings(
    repository: RegulatoryFilingChunkEmbeddingRepository,
    embedding_policy: EmbeddingPolicy,
    vectors_by_chunk_id: Mapping[str, Sequence[float]],
) -> None:
    """Claim pending embeddings, then complete them and commit, as a worker would."""
    tokens = await _claim_embeddings(repository, embedding_policy, vectors_by_chunk_id)
    await repository.complete_claimed(
        embedding_policy=embedding_policy,
        vectors_by_chunk_id=vectors_by_chunk_id,
        claim_tokens_by_chunk_id=tokens,
    )


async def fail_embeddings(
    repository: RegulatoryFilingChunkEmbeddingRepository,
    embedding_policy: EmbeddingPolicy,
    chunk_ids: Sequence[str],
) -> None:
    """Claim pending embeddings, then record their failure and commit."""
    tokens = await _claim_embeddings(repository, embedding_policy, chunk_ids)
    await repository.fail_claimed(
        embedding_policy=embedding_policy,
        claim_tokens_by_chunk_id=tokens,
        error_type="RuntimeError",
        error_message="provider unavailable",
    )


async def _claim_embeddings(
    repository: RegulatoryFilingChunkEmbeddingRepository,
    embedding_policy: EmbeddingPolicy,
    chunk_ids: Collection[str],
) -> dict[str, UUID]:
    """Claim exactly the requested pending embeddings, or raise ValueError."""
    claims = await repository.claim_batch(
        embedding_policy=embedding_policy,
        chunk_ids=list(chunk_ids),
        limit=len(chunk_ids),
        lease_duration=timedelta(minutes=5),
    )
    if len(claims) != len(chunk_ids):
        raise ValueError("Test embeddings cannot all be claimed")
    return {claim.chunk_id: claim.claim_token for claim in claims}


async def expire_memo_claim(
    sessions: async_sessionmaker[AsyncSession], run_id: UUID
) -> None:
    """Move a memo run's claim expiry just behind the database clock."""
    async with sessions() as session, session.begin():
        await session.execute(
            update(ResearchMemoRun)
            .where(ResearchMemoRun.id == run_id)
            .values(claim_expires_at=func.clock_timestamp() - timedelta(seconds=1))
        )
