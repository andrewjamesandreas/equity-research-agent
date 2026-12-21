"""Durable persistence and retrieval for filing-chunk embeddings."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

from sqlalchemy import ColumnElement, Select, and_, func, literal_column, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from uuid import UUID, uuid4

from app.services.documents.regulatory_filings.policies import (
    ChunkingPolicy,
    EmbeddingPolicy,
    RetrievalFilters,
    RetrievedChunk,
)
from database.failure_details import failure_detail_for_storage
from database.crud.base import SqlAlchemyBaseRepository
from database.crud.documents.regulatory_filing_chunking_operations import (
    selected_chunk_operation,
)
from database.documents.models import (
    RegulatoryFilingChunkEmbedding,
    RegulatoryFilingChunkEmbeddingStatus,
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecFilingDocument,
    SecFilingProcessingJobDocument,
)

_MAX_ERROR_TYPE_LENGTH = 128
_MAX_ERROR_MESSAGE_LENGTH = 2_000


def _keyword_tsquery(query_text: str | tuple[str, ...]) -> ColumnElement:
    """Bind plain wordings as AND terms, with OR between alternative entries."""
    wordings = (query_text,) if isinstance(query_text, str) else query_text
    if not wordings or any(not wording.strip() for wording in wordings):
        raise ValueError("Keyword query requires nonblank wording or alternatives")
    config = literal_column("'english'::regconfig")
    query = func.plainto_tsquery(config, wordings[0])
    for wording in wordings[1:]:
        query = query.op("||")(func.plainto_tsquery(config, wording))
    return query


class StaleEmbeddingClaimError(RuntimeError):
    """A worker tried to finish work after losing its embedding lease."""


@dataclass(frozen=True)
class RegulatoryFilingChunkEmbeddingClaim:
    """Detached embedding work safely owned by one worker."""

    chunk_id: str
    chunk_content: str
    claim_token: UUID
    claim_expires_at: datetime


class RegulatoryFilingChunkEmbeddingRepository(
    SqlAlchemyBaseRepository[RegulatoryFilingChunkEmbedding]
):
    """Persist and retrieve policy-specific filing-chunk embeddings.

    Each row represents one immutable chunk under one exact embedding policy.
    """

    def __init__(self, session: AsyncSession):
        """Initialize the repository.

        Args:
            session: Async database session used for persistence and retrieval.
        """
        super().__init__(model=RegulatoryFilingChunkEmbedding, session=session)

    async def create_or_reuse(
        self, chunk_id: str, embedding_policy: EmbeddingPolicy
    ) -> RegulatoryFilingChunkEmbedding:
        """Create or return the lifecycle row for one chunk and exact policy.

        Args:
            chunk_id: Deterministic identity of the persisted filing chunk.
            embedding_policy: Policy that defines the vector representation.

        Returns:
            The existing or newly created pending embedding row.

        Raises:
            IntegrityError: If a concurrent insert fails and the row cannot be read.
        """
        existing = await self.get_by_identity(chunk_id, embedding_policy)
        if existing is not None:
            return existing
        embedding = RegulatoryFilingChunkEmbedding(
            chunk_id=chunk_id,
            embedding_policy_id=embedding_policy.policy_id,
            embedding_policy_version=embedding_policy.version,
            embedding_model=embedding_policy.model,
            embedding_model_revision=embedding_policy.model_revision,
            embedding_dimension=embedding_policy.embedding_dimension,
            embedding_normalization=embedding_policy.normalization,
            embedding_status=RegulatoryFilingChunkEmbeddingStatus.PENDING,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(embedding)
                await self.session.flush()
        except IntegrityError:
            existing = await self.get_by_identity(chunk_id, embedding_policy)
            if existing is None:
                raise
            return existing
        return embedding

    async def get_by_identity(
        self, chunk_id: str, embedding_policy: EmbeddingPolicy
    ) -> RegulatoryFilingChunkEmbedding | None:
        """Return the row for one chunk and exact embedding policy.

        Args:
            chunk_id: Deterministic identity of the persisted filing chunk.
            embedding_policy: Policy that identifies the vector representation.

        Returns:
            The matching embedding row, if it exists.
        """
        result = await self.session.execute(
            select(self.model).where(
                self.model.chunk_id == chunk_id,
                *self._embedding_policy_conditions(embedding_policy),
            )
        )
        return result.scalar_one_or_none()

    async def get_multi(
        self, *, chunk_ids: Iterable[str], embedding_policy: EmbeddingPolicy
    ) -> list[RegulatoryFilingChunkEmbedding]:
        """Return existing embeddings for chunk IDs under one exact policy.

        Args:
            chunk_ids: Deterministic chunk identities to look up.
            embedding_policy: Policy that identifies the vector representation.

        Returns:
            Matching embedding rows in database order. Missing IDs are omitted.
        """
        unique_chunk_ids = list(dict.fromkeys(chunk_ids))
        if not unique_chunk_ids:
            return []
        result = await self.session.execute(
            select(self.model).where(
                self.model.chunk_id.in_(unique_chunk_ids),
                *self._embedding_policy_conditions(embedding_policy),
            )
        )
        return list(result.scalars().all())

    async def claim_batch(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        limit: int,
        lease_duration: timedelta,
        chunk_ids: Iterable[str] | None = None,
        now: datetime | None = None,
    ) -> list[RegulatoryFilingChunkEmbeddingClaim]:
        """Atomically claim a bounded set of pending, retryable, or expired rows.

        The caller commits the claims before invoking the embedding provider, so
        no database transaction stays open while vectors are encoded.
        """
        if limit <= 0 or lease_duration <= timedelta(0):
            raise ValueError("limit and lease_duration must be positive")
        claimed_at = now or datetime.now(timezone.utc)
        claimable = or_(
            self.model.embedding_status == RegulatoryFilingChunkEmbeddingStatus.PENDING,
            and_(
                self.model.embedding_status
                == RegulatoryFilingChunkEmbeddingStatus.FAILED,
                self.model.retryable.is_(True),
            ),
            and_(
                self.model.embedding_status
                == RegulatoryFilingChunkEmbeddingStatus.RUNNING,
                self.model.claim_expires_at <= claimed_at,
            ),
        )
        conditions: list[ColumnElement[bool]] = [
            claimable,
            *self._embedding_policy_conditions(embedding_policy),
        ]
        if chunk_ids is not None:
            unique_chunk_ids = list(dict.fromkeys(chunk_ids))
            if not unique_chunk_ids:
                return []
            conditions.append(self.model.chunk_id.in_(unique_chunk_ids))
        statement = (
            select(self.model)
            .options(selectinload(self.model.chunk))
            .where(*conditions)
            .order_by(self.model.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        embeddings = list((await self.session.execute(statement)).scalars())
        for embedding in embeddings:
            embedding.embedding_status = RegulatoryFilingChunkEmbeddingStatus.RUNNING
            embedding.attempt_count += 1
            embedding.claimed_at = claimed_at
            embedding.claim_token = uuid4()
            embedding.claim_expires_at = claimed_at + lease_duration
            embedding.started_at = embedding.started_at or claimed_at
            embedding.finished_at = None
            embedding.retryable = None
            embedding.embedding_error_type = None
            embedding.embedding_error_message = None
        await self.session.flush()
        claims = []
        for embedding in embeddings:
            if embedding.claim_token is None or embedding.claim_expires_at is None:
                raise AssertionError("Claimed embedding is missing its lease")
            claims.append(
                RegulatoryFilingChunkEmbeddingClaim(
                    chunk_id=embedding.chunk_id,
                    chunk_content=embedding.chunk.chunk_content,
                    claim_token=embedding.claim_token,
                    claim_expires_at=embedding.claim_expires_at,
                )
            )
        return claims

    async def complete_claimed(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        vectors_by_chunk_id: Mapping[str, Sequence[float]],
        claim_tokens_by_chunk_id: Mapping[str, UUID],
        now: datetime | None = None,
    ) -> list[RegulatoryFilingChunkEmbedding]:
        """Complete vectors only when every supplied lease is still current."""
        if set(vectors_by_chunk_id) != set(claim_tokens_by_chunk_id):
            raise ValueError("Every vector must have its claim token")
        for chunk_id, vector in vectors_by_chunk_id.items():
            if len(vector) != embedding_policy.embedding_dimension or not all(
                isfinite(value) for value in vector
            ):
                raise ValueError(f"Invalid vector for chunk {chunk_id}")
        embeddings, completed_at = await self._get_current_claims_or_raise(
            embedding_policy, claim_tokens_by_chunk_id, now
        )
        for embedding in embeddings:
            embedding.embedding_vector = list(vectors_by_chunk_id[embedding.chunk_id])
            embedding.embedding_status = RegulatoryFilingChunkEmbeddingStatus.COMPLETED
            embedding.embedded_at = completed_at
            embedding.finished_at = completed_at
            embedding.claim_token = None
            embedding.claim_expires_at = None
        await self.session.flush()
        return embeddings

    async def fail_claimed(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        claim_tokens_by_chunk_id: Mapping[str, UUID],
        error_type: str,
        error_message: str,
        retryable: bool = True,
        now: datetime | None = None,
    ) -> list[RegulatoryFilingChunkEmbedding]:
        """Record a bounded failure only for the current unexpired claims."""
        embeddings, failed_at = await self._get_current_claims_or_raise(
            embedding_policy, claim_tokens_by_chunk_id, now
        )
        for embedding in embeddings:
            embedding.embedding_status = RegulatoryFilingChunkEmbeddingStatus.FAILED
            embedding.embedding_vector = None
            embedding.embedded_at = None
            embedding.finished_at = failed_at
            embedding.claim_token = None
            embedding.claim_expires_at = None
            embedding.retryable = retryable
            embedding.embedding_error_type = (
                error_type[:_MAX_ERROR_TYPE_LENGTH] or "UnknownError"
            )
            embedding.embedding_error_message = failure_detail_for_storage(
                error_message,
                max_length=_MAX_ERROR_MESSAGE_LENGTH,
                fallback="No failure detail",
            )
        await self.session.flush()
        return embeddings

    async def renew_claimed(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        claim_tokens_by_chunk_id: Mapping[str, UUID],
        lease_duration: timedelta,
        now: datetime | None = None,
    ) -> None:
        """Extend every current claim atomically without replacing its ownership.

        Time is sampled after acquiring row locks. A missing, expired, terminal,
        or superseded row rejects the entire group without extending any lease.
        Existing later deadlines are preserved. The caller commits.
        """
        if lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be positive")
        if not claim_tokens_by_chunk_id:
            return
        embeddings, renewed_at = await self._get_current_claims_or_raise(
            embedding_policy, claim_tokens_by_chunk_id, now
        )
        for embedding in embeddings:
            embedding.claim_expires_at = max(
                embedding.claim_expires_at or renewed_at, renewed_at + lease_duration
            )
        await self.session.flush()

    async def _get_current_claims_or_raise(
        self,
        embedding_policy: EmbeddingPolicy,
        claim_tokens_by_chunk_id: Mapping[str, UUID],
        now: datetime | None,
    ) -> tuple[list[RegulatoryFilingChunkEmbedding], datetime]:
        """Lock fresh persisted rows, then validate the whole group's ownership.

        Raises:
            StaleEmbeddingClaimError: A row is missing, expired, terminal or
                claimed by another worker. The caller ends the transaction to
                release the rows this read locked.
        """
        if not claim_tokens_by_chunk_id:
            return [], now or datetime.now(timezone.utc)
        embeddings = list(
            (
                await self.session.execute(
                    select(self.model)
                    .where(
                        self.model.chunk_id.in_(claim_tokens_by_chunk_id),
                        *self._embedding_policy_conditions(embedding_policy),
                    )
                    .order_by(self.model.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        checked_at = now or datetime.now(timezone.utc)
        if len(embeddings) != len(claim_tokens_by_chunk_id) or any(
            embedding.embedding_status != RegulatoryFilingChunkEmbeddingStatus.RUNNING
            or embedding.claim_token != claim_tokens_by_chunk_id.get(embedding.chunk_id)
            or embedding.claim_expires_at is None
            or embedding.claim_expires_at <= checked_at
            for embedding in embeddings
        ):
            raise StaleEmbeddingClaimError(
                "Embedding work is not owned by this claimant"
            )
        return embeddings, checked_at

    async def similarity_search_selected(
        self,
        *,
        processing_job_id: UUID,
        query_embedding: Sequence[float],
        chunking_policy: ChunkingPolicy,
        embedding_policy: EmbeddingPolicy,
        top_k: int,
        filters: RetrievalFilters | None = None,
        document_ids: tuple[int, ...] | None = None,
    ) -> list[RetrievedChunk]:
        """Rank only chunks belonging to one immutable Selected Filing Set.

        The selected-set join is deliberately part of the candidate query,
        before vector ordering, so optional filters can only narrow that set.

        Args:
            processing_job_id: Authoritative prepared SEC job.
            query_embedding: Query vector under the pinned embedding policy.
            chunking_policy: Exact required chunking representation.
            embedding_policy: Exact required embedding representation.
            top_k: Maximum ranked results returned.
            filters: Additional provenance restrictions before ranking.
            document_ids: Saved retrieval subset; None uses the full selection.

        Returns:
            Ranked cited chunks from the eligible document intersection.

        Raises:
            ValueError: The result limit or query vector is invalid.
        """
        if (
            top_k <= 0
            or len(query_embedding) != embedding_policy.embedding_dimension
            or not all(isfinite(value) for value in query_embedding)
        ):
            raise ValueError("Invalid similarity search arguments")
        distance = self.model.embedding_vector.cosine_distance(
            list(query_embedding)
        ).label("distance")
        statement = self._selected_search_statement(
            processing_job_id=processing_job_id,
            chunking_policy=chunking_policy,
            embedding_policy=embedding_policy,
            rank_value=distance,
        )
        if document_ids is not None:
            statement = statement.where(SecFilingDocument.id.in_(document_ids))
        result = await self.session.execute(
            self._apply_filters(statement, filters)
            .order_by(distance, RegulatoryFilingChunks.chunk_id)
            .limit(top_k)
        )
        return [
            self._retrieved_chunk(
                chunk, operation, document, 1.0 - distance_value, embedding_policy
            )
            for chunk, operation, document, distance_value in result.all()
        ]

    async def keyword_search_selected(
        self,
        *,
        processing_job_id: UUID,
        query_text: str | tuple[str, ...],
        chunking_policy: ChunkingPolicy,
        embedding_policy: EmbeddingPolicy,
        top_k: int,
        filters: RetrievalFilters | None = None,
        document_ids: tuple[int, ...] | None = None,
    ) -> list[RetrievedChunk]:
        """Rank English full-text matches inside one pinned Selected Filing Set.

        Candidate eligibility, filters, and citation provenance match semantic
        search. Wordings use English plainto_tsquery; alternative entries use OR.
        All alternatives share one ts_rank ordering and result limit. Query text
        is bound as data and ties use chunk ID order.

        Args:
            processing_job_id: Authoritative prepared SEC job.
            query_text: Fixed keyword wording or supported alternatives.
            chunking_policy: Exact required chunking representation.
            embedding_policy: Exact required embedding representation.
            top_k: Maximum ranked results returned.
            filters: Additional provenance restrictions before ranking.
            document_ids: Saved retrieval subset; None uses the full selection.

        Returns:
            Ranked cited chunks from the eligible document intersection.

        Raises:
            ValueError: The limit, wording, or alternatives are invalid.
        """
        if top_k <= 0:
            raise ValueError("Invalid selected keyword search arguments")
        config = literal_column("'english'::regconfig")
        vector = func.to_tsvector(config, RegulatoryFilingChunks.chunk_content)
        query = _keyword_tsquery(query_text)
        relevance = func.ts_rank(vector, query).label("relevance")
        statement = self._selected_search_statement(
            processing_job_id=processing_job_id,
            chunking_policy=chunking_policy,
            embedding_policy=embedding_policy,
            rank_value=relevance,
        ).where(vector.bool_op("@@")(query))
        if document_ids is not None:
            statement = statement.where(SecFilingDocument.id.in_(document_ids))
        result = await self.session.execute(
            self._apply_filters(statement, filters)
            .order_by(relevance.desc(), RegulatoryFilingChunks.chunk_id)
            .limit(top_k)
        )
        return [
            self._retrieved_chunk(chunk, operation, document, score, embedding_policy)
            for chunk, operation, document, score in result.all()
        ]

    async def searchable_document_ids(
        self,
        *,
        processing_job_id: UUID,
        document_ids: tuple[int, ...],
        chunking_policy: ChunkingPolicy,
        embedding_policy: EmbeddingPolicy,
    ) -> set[int]:
        """Find scoped filings with a complete, nonempty set of searchable chunks."""
        operation = RegulatoryFilingChunkingOperation
        statement = (
            self._selected_search_statement(
                processing_job_id=processing_job_id,
                chunking_policy=chunking_policy,
                embedding_policy=embedding_policy,
                rank_value=literal_column("0.0"),
            )
            .with_only_columns(SecFilingDocument.id)
            .where(SecFilingDocument.id.in_(document_ids))
            .group_by(SecFilingDocument.id, operation.id, operation.chunk_count)
            .having(func.count(RegulatoryFilingChunks.id) == operation.chunk_count)
        )
        return set(await self.session.scalars(statement))

    def _selected_search_statement(
        self,
        *,
        processing_job_id: UUID,
        chunking_policy: ChunkingPolicy,
        embedding_policy: EmbeddingPolicy,
        rank_value: ColumnElement[float],
    ) -> Select:
        """Share selected-set and exact policy eligibility between search methods."""
        statement: Select = (
            select(
                RegulatoryFilingChunks,
                RegulatoryFilingChunkingOperation,
                SecFilingDocument,
                rank_value,
            )
            .select_from(RegulatoryFilingChunks)
            .join(self.model, self.model.chunk_id == RegulatoryFilingChunks.chunk_id)
            .join(
                RegulatoryFilingChunkingOperation,
                RegulatoryFilingChunks.chunking_operation_id
                == RegulatoryFilingChunkingOperation.id,
            )
            .join(
                SecFilingDocument,
                RegulatoryFilingChunkingOperation.filing_document_id
                == SecFilingDocument.id,
            )
            .join(
                SecFilingProcessingJobDocument,
                SecFilingProcessingJobDocument.filing_document_id
                == SecFilingDocument.id,
            )
            .where(
                SecFilingProcessingJobDocument.processing_job_id == processing_job_id,
                selected_chunk_operation(),
                self.model.embedding_status
                == RegulatoryFilingChunkEmbeddingStatus.COMPLETED,
                RegulatoryFilingChunkingOperation.status
                == RegulatoryFilingChunkingOperationStatus.COMPLETED,
                RegulatoryFilingChunkingOperation.chunker_policy_id
                == chunking_policy.policy_id,
                RegulatoryFilingChunkingOperation.chunker_policy_version
                == chunking_policy.version,
                RegulatoryFilingChunkingOperation.chunker_strategy
                == chunking_policy.strategy.value,
                RegulatoryFilingChunkingOperation.chunker_tokenizer
                == chunking_policy.tokenizer,
                RegulatoryFilingChunkingOperation.chunker_max_tokens
                == chunking_policy.max_tokens,
                RegulatoryFilingChunkingOperation.chunker_overlap_tokens
                == chunking_policy.overlap_tokens,
                *self._embedding_policy_conditions(embedding_policy),
            )
        )
        return statement

    async def similarity_search_prepared(
        self,
        *,
        document_ids: tuple[int, ...],
        operation_ids: tuple[UUID, ...],
        query_embedding: Sequence[float],
        embedding_policy: EmbeddingPolicy,
        top_k: int,
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        """Search only completed chunks and exact embeddings in a prepared scope."""
        if (
            not document_ids
            or not operation_ids
            or top_k <= 0
            or len(query_embedding) != embedding_policy.embedding_dimension
            or not all(isfinite(value) for value in query_embedding)
        ):
            raise ValueError("Invalid prepared similarity search arguments")
        distance = self.model.embedding_vector.cosine_distance(
            list(query_embedding)
        ).label("distance")
        statement = self._prepared_search_statement(
            document_ids=document_ids,
            operation_ids=operation_ids,
            embedding_policy=embedding_policy,
            rank_value=distance,
        )
        result = await self.session.execute(
            self._apply_filters(statement, filters)
            .order_by(distance, RegulatoryFilingChunks.chunk_id)
            .limit(top_k)
        )
        return [
            self._retrieved_chunk(
                chunk, operation, document, 1.0 - distance_value, embedding_policy
            )
            for chunk, operation, document, distance_value in result.all()
        ]

    async def keyword_search_prepared(
        self,
        *,
        document_ids: tuple[int, ...],
        operation_ids: tuple[UUID, ...],
        query_text: str | tuple[str, ...],
        embedding_policy: EmbeddingPolicy,
        top_k: int,
        text_search_config: str = "english",
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        """Rank full-text matches in the same eligible scope as semantic search.

        Args:
            document_ids: Exact prepared documents eligible for retrieval.
            operation_ids: Exact completed chunking operations in the scenario.
            query_text: Plain wording or nonempty OR alternatives, bound as data.
            embedding_policy: Exact completed embedding required for eligibility.
            top_k: Maximum number of ranked matches to return.
            text_search_config: Pinned configuration supported by the GIN index.
            filters: Provenance filters applied before ranking.

        Returns:
            Cited chunks ordered by descending text relevance and chunk ID.

        Raises:
            ValueError: If scope, query, limit, or configuration is invalid.
        """
        if (
            not document_ids
            or not operation_ids
            or top_k <= 0
            or text_search_config != "english"
        ):
            raise ValueError("Invalid prepared keyword search arguments")
        # The constant expression matches the GIN index, including prepared SQL.
        config = literal_column("'english'::regconfig")
        vector = func.to_tsvector(config, RegulatoryFilingChunks.chunk_content)
        query = _keyword_tsquery(query_text)
        relevance = func.ts_rank(vector, query).label("relevance")
        statement = self._prepared_search_statement(
            document_ids=document_ids,
            operation_ids=operation_ids,
            embedding_policy=embedding_policy,
            rank_value=relevance,
        ).where(vector.bool_op("@@")(query))
        result = await self.session.execute(
            self._apply_filters(statement, filters)
            .order_by(relevance.desc(), RegulatoryFilingChunks.chunk_id)
            .limit(top_k)
        )
        return [
            self._retrieved_chunk(chunk, operation, document, score, embedding_policy)
            for chunk, operation, document, score in result.all()
        ]

    def _prepared_search_statement(
        self,
        *,
        document_ids: tuple[int, ...],
        operation_ids: tuple[UUID, ...],
        embedding_policy: EmbeddingPolicy,
        rank_value: ColumnElement[float],
    ) -> Select:
        """Select cited candidates with identical eligibility for both methods.

        Args:
            document_ids: Pinned documents eligible for retrieval.
            operation_ids: Pinned chunking operations, required to be completed.
            embedding_policy: Exact completed embedding required for candidates.
            rank_value: SQL expression projecting a method's distance or relevance.

        Returns:
            A statement joining chunks, operations, documents, and exact completed
            embeddings. Callers apply provenance filters, ordering, and limits.
        """
        statement: Select = (
            select(
                RegulatoryFilingChunks,
                RegulatoryFilingChunkingOperation,
                SecFilingDocument,
                rank_value,
            )
            .join(self.model, self.model.chunk_id == RegulatoryFilingChunks.chunk_id)
            .join(
                RegulatoryFilingChunkingOperation,
                RegulatoryFilingChunks.chunking_operation_id
                == RegulatoryFilingChunkingOperation.id,
            )
            .join(
                SecFilingDocument,
                RegulatoryFilingChunkingOperation.filing_document_id
                == SecFilingDocument.id,
            )
            .where(
                SecFilingDocument.id.in_(document_ids),
                RegulatoryFilingChunkingOperation.id.in_(operation_ids),
                self.model.embedding_status
                == RegulatoryFilingChunkEmbeddingStatus.COMPLETED,
                RegulatoryFilingChunkingOperation.status
                == RegulatoryFilingChunkingOperationStatus.COMPLETED,
                *self._embedding_policy_conditions(embedding_policy),
            )
        )
        return statement

    @staticmethod
    def _retrieved_chunk(
        chunk: RegulatoryFilingChunks,
        operation: RegulatoryFilingChunkingOperation,
        sec_document: SecFilingDocument,
        score: float,
        embedding_policy: EmbeddingPolicy,
    ) -> RetrievedChunk:
        """Project a ranked persistence row into complete public citation data.

        Args:
            chunk: Immutable chunk text and source offsets.
            operation: Completed operation that owns the chunk.
            sec_document: Source SEC Filing Document with citation identity.
            score: Method-specific cosine similarity or text relevance. RRF uses
                the result's rank rather than comparing scores across methods.
            embedding_policy: Exact embedding policy used for candidate eligibility.

        Returns:
            A citation containing source, chunking, and embedding provenance.
        """
        return RetrievedChunk(
            chunk_id=chunk.chunk_id,
            content=chunk.chunk_content,
            score=score,
            document_id=sec_document.id,
            filing_section=chunk.filing_section,
            section_heading=chunk.chunk_metadata.get("section_heading"),
            source_anchor=chunk.chunk_metadata.get("source_anchor"),
            source_url=sec_document.source_url,
            cik=sec_document.cik,
            accession_number=sec_document.accession_number,
            document_name=sec_document.document_name,
            form_type=sec_document.form_type,
            filing_date=sec_document.filing_date,
            operation_id=operation.id,
            document_sha256=sec_document.content_sha256,
            chunking_policy_id=chunk.chunker_policy_id,
            chunking_policy_version=chunk.chunker_policy_version,
            embedding_policy_id=embedding_policy.policy_id,
            embedding_policy_version=embedding_policy.version,
            embedding_model=embedding_policy.model,
            embedding_model_revision=embedding_policy.model_revision,
            section_path=chunk.section_path,
            start_offset=chunk.start_offset,
            end_offset=chunk.end_offset,
            chunk_index=chunk.chunk_index,
        )

    def _embedding_policy_conditions(
        self, policy: EmbeddingPolicy
    ) -> tuple[ColumnElement[bool], ...]:
        """Build predicates that identify one exact embedding policy.

        Args:
            policy: Policy whose complete identity must match.

        Returns:
            SQLAlchemy predicates for the policy identity fields.
        """
        return (
            self.model.embedding_policy_id == policy.policy_id,
            self.model.embedding_policy_version == policy.version,
            self.model.embedding_model == policy.model,
            self.model.embedding_model_revision == policy.model_revision,
            self.model.embedding_dimension == policy.embedding_dimension,
            self.model.embedding_normalization == policy.normalization,
        )

    @staticmethod
    def _apply_filters(statement: Select, filters: RetrievalFilters | None) -> Select:
        """Apply optional filing-provenance filters to a retrieval statement.

        Args:
            statement: Retrieval statement joining chunks to source provenance.
            filters: Optional filters that restrict retrieval candidates.

        Returns:
            The statement with all supplied filters applied.
        """
        if filters is None:
            return statement
        if filters.accession_number is not None:
            statement = statement.where(
                SecFilingDocument.accession_number == filters.accession_number
            )
        if filters.form_type is not None:
            statement = statement.where(
                SecFilingDocument.form_type == filters.form_type
            )
        if filters.filing_section is not None:
            statement = statement.where(
                RegulatoryFilingChunks.filing_section == filters.filing_section.value
            )
        return statement
