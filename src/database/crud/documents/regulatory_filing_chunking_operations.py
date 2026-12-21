"""Durable leases and atomic completion for SEC Filing Chunk Sets."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.regulatory_filings.policies import (
    ChunkMetadata,
    ChunkPayload,
    ChunkingPolicy,
    RegulatoryFilingCreateRequest,
)
from database.failure_details import failure_detail_for_storage
from database.crud.base import SqlAlchemyBaseRepository
from database.crud.documents.regulatory_filing_chunks import (
    RegulatoryFilingChunkRepository,
)
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecFilingDocument,
    SecFilingProcessingJobDocument,
)

_MAX_ERROR_TYPE_LENGTH = 128
_MAX_ERROR_MESSAGE_LENGTH = 2000


def selected_chunk_operation() -> ColumnElement[bool]:
    """Legacy jobs used generation zero. New jobs pin their exact representation."""
    selected = SecFilingProcessingJobDocument
    operation = RegulatoryFilingChunkingOperation
    return or_(
        selected.chunking_operation_id == operation.id,
        and_(selected.chunking_operation_id.is_(None), operation.generation == 0),
    )


class StaleChunkingClaimError(RuntimeError):
    """A worker no longer owns the current unexpired operation lease."""


@dataclass(frozen=True)
class ChunkingSourceDocument:
    """Worker-safe snapshot of immutable SEC Filing Document provenance."""

    id: int
    object_key: str
    content_sha256: str
    content_length: int
    form_type: str
    filing_date: date
    source_url: str
    cik: str
    accession_number: str
    document_name: str


@dataclass(frozen=True)
class RegulatoryFilingChunkingClaim:
    """Claim outcome detached from the transaction that acquired its lease."""

    operation_id: UUID
    status: RegulatoryFilingChunkingOperationStatus
    attempt_count: int
    claim_token: UUID | None
    claim_expires_at: datetime | None
    retryable: bool | None
    source_document: ChunkingSourceDocument
    error_type: str | None
    error_message: str | None
    generation: int
    parser_version: str | None
    verified_parser_version: str | None
    chunk_count: int | None

    def verified_by(self, parser_version: str, *, require_chunks: bool) -> bool:
        """A producer or exact replay certifies this policy-specific generation."""
        return (not require_chunks or bool(self.chunk_count)) and parser_version in (
            self.parser_version,
            self.verified_parser_version,
        )


class RegulatoryFilingChunkingOperationRepository(
    SqlAlchemyBaseRepository[RegulatoryFilingChunkingOperation]
):
    """Coordinate short chunking claims and atomic Filing Chunk Set writes."""

    def __init__(
        self, session: AsyncSession, *, processing_job_id: UUID | None = None
    ) -> None:
        """Initialize the repository with the session it stages in; the caller commits."""

        super().__init__(model=RegulatoryFilingChunkingOperation, session=session)
        self.processing_job_id = processing_job_id

    async def _record_job_parser(
        self, operation: RegulatoryFilingChunkingOperation
    ) -> None:
        """Snapshot the producer for this run, including when it reuses completed chunks."""
        if self.processing_job_id is not None:
            await self.session.execute(
                update(SecFilingProcessingJobDocument)
                .where(
                    SecFilingProcessingJobDocument.processing_job_id
                    == self.processing_job_id,
                    SecFilingProcessingJobDocument.filing_document_id
                    == operation.filing_document_id,
                )
                .values(
                    chunking_operation_id=operation.id,
                    parser_version=(
                        operation.parser_version
                        if operation.parser_attempt == operation.attempt_count
                        else None
                    ),
                )
            )

    async def claim(
        self,
        filing_document_id: int,
        policy: ChunkingPolicy,
        *,
        lease_duration: timedelta,
        now: datetime | None = None,
    ) -> RegulatoryFilingChunkingClaim:
        """Create or claim one exact operation; the caller commits the claim.

        Raises:
            ValueError: The source document is missing. The caller rolls back
                the pending operation this call staged.
        """

        if lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be greater than zero")
        claimed_at = now or datetime.now(timezone.utc)
        identity = self._identity(filing_document_id, policy)
        await self._create_pending(identity)
        current = await self._get_by_identity(identity)
        if current is None:
            raise ValueError("Chunking operation disappeared during claim")
        claimed = await self._claim_available(
            {**identity, "generation": current.generation},
            claimed_at=claimed_at,
            lease_duration=lease_duration,
        )
        operation = claimed or await self._get_by_identity(identity)
        source = await self.session.get(SecFilingDocument, filing_document_id)
        if operation is None or source is None:
            raise ValueError(f"SEC Filing Document {filing_document_id} does not exist")
        if operation.status is RegulatoryFilingChunkingOperationStatus.FAILED:
            await self._record_job_parser(operation)
        return self._claim_snapshot(operation, source, owns_claim=claimed is not None)

    async def _create_pending(self, identity: dict[str, object]) -> None:
        """Idempotently create the pending operation for one identity."""

        await self.session.execute(
            insert(self.model)
            .values(
                id=uuid4(),
                **identity,
                status=RegulatoryFilingChunkingOperationStatus.PENDING,
                attempt_count=0,
            )
            .on_conflict_do_nothing(
                constraint="uq_regulatory_filing_chunking_operation_identity"
            )
        )

    async def _claim_available(
        self,
        identity: dict[str, object],
        *,
        claimed_at: datetime,
        lease_duration: timedelta,
    ) -> RegulatoryFilingChunkingOperation | None:
        """Claim pending, retryable failed, or expired work atomically."""

        claim_token = uuid4()
        return (
            await self.session.execute(
                update(self.model)
                .where(
                    *self._identity_conditions(identity),
                    or_(
                        self.model.status
                        == RegulatoryFilingChunkingOperationStatus.PENDING,
                        and_(
                            self.model.status
                            == RegulatoryFilingChunkingOperationStatus.FAILED,
                            self.model.retryable.is_(True),
                        ),
                        and_(
                            self.model.status
                            == RegulatoryFilingChunkingOperationStatus.RUNNING,
                            self.model.claim_expires_at <= claimed_at,
                        ),
                    ),
                )
                .values(
                    status=RegulatoryFilingChunkingOperationStatus.RUNNING,
                    attempt_count=self.model.attempt_count + 1,
                    claimed_at=claimed_at,
                    claim_token=claim_token,
                    claim_expires_at=claimed_at + lease_duration,
                    started_at=func.coalesce(self.model.started_at, claimed_at),
                    finished_at=None,
                    retryable=None,
                    parser_version=None,
                    parser_attempt=None,
                    error_type=None,
                    error_message=None,
                    chunk_count=None,
                )
                .returning(self.model)
            )
        ).scalar_one_or_none()

    async def complete(
        self,
        *,
        operation_id: UUID,
        claim_token: UUID | None,
        chunks: Sequence[RegulatoryFilingCreateRequest],
        review_detail: str | None = None,
        parser_version: str | None = None,
        now: datetime | None = None,
    ) -> RegulatoryFilingChunkingOperation:
        """Atomically persist every chunk and fence completion by lease token.

        A failure rolls back to a savepoint, so nothing from this call stays
        staged; the caller commits either way to end the transaction.
        """

        completed_at = now or datetime.now(timezone.utc)
        async with self.session.begin_nested():
            operation = await self._get_claimed_operation(
                operation_id, claim_token, completed_at
            )
            await self._write_completed(
                operation, chunks, review_detail, parser_version, completed_at
            )
        return operation

    async def _write_completed(
        self,
        operation: RegulatoryFilingChunkingOperation,
        chunks: Sequence[RegulatoryFilingCreateRequest],
        review_detail: str | None,
        parser_version: str | None,
        completed_at: datetime,
    ) -> None:
        await RegulatoryFilingChunkRepository(self.session).create_or_reuse(
            chunks,
            operation_id=operation.id,
        )
        operation.status = RegulatoryFilingChunkingOperationStatus.COMPLETED
        operation.claim_token = None
        operation.claim_expires_at = None
        operation.finished_at = completed_at
        operation.review_detail = review_detail
        operation.chunk_count = len(chunks)
        operation.parser_version = parser_version
        operation.parser_attempt = operation.attempt_count if parser_version else None
        await self._record_job_parser(operation)
        await self.session.flush()

    async def fail(
        self,
        *,
        operation_id: UUID,
        claim_token: UUID | None,
        error_type: str,
        error_message: str,
        retryable: bool,
        parser_version: str | None = None,
        now: datetime | None = None,
    ) -> RegulatoryFilingChunkingOperation:
        """Record a bounded failure only for the current unexpired claimant.

        Raises:
            StaleChunkingClaimError: Another claimant owns the operation. The
                caller commits to end the transaction.
        """

        failed_at = now or datetime.now(timezone.utc)
        failed = (
            await self.session.execute(
                update(self.model)
                .where(
                    self.model.id == operation_id,
                    self.model.status
                    == RegulatoryFilingChunkingOperationStatus.RUNNING,
                    self.model.claim_token == claim_token,
                    self.model.claim_expires_at > failed_at,
                )
                .values(
                    status=RegulatoryFilingChunkingOperationStatus.FAILED,
                    claim_token=None,
                    claim_expires_at=None,
                    finished_at=failed_at,
                    retryable=retryable,
                    parser_version=parser_version,
                    parser_attempt=self.model.attempt_count if parser_version else None,
                    error_type=error_type[:_MAX_ERROR_TYPE_LENGTH] or "UnknownError",
                    error_message=failure_detail_for_storage(
                        error_message,
                        max_length=_MAX_ERROR_MESSAGE_LENGTH,
                        fallback="No failure detail",
                    ),
                    chunk_count=None,
                )
                .returning(self.model)
            )
        ).scalar_one_or_none()
        if failed is None:
            raise StaleChunkingClaimError(
                f"Chunking operation {operation_id} is not owned by this claimant"
            )
        await self._record_job_parser(failed)
        return failed

    @asynccontextmanager
    async def locked_cache(
        self,
        claim: RegulatoryFilingChunkingClaim,
        policy: ChunkingPolicy,
    ) -> AsyncIterator[RegulatoryFilingChunkingClaim]:
        """Serialise historical replay only for one document and policy.

        A completed generation stays readable while its replacement is built.
        Ordinary verified cache hits do not need this lock. The lock lasts until
        the caller commits or rolls back.
        """
        identity = self._identity(claim.source_document.id, policy)
        await self.session.execute(
            select(self.model.id)
            .where(*self._identity_conditions(identity), self.model.generation == 0)
            .with_for_update()
        )
        latest = await self._get_by_identity(identity)
        if (
            latest is None
            or latest.status is not RegulatoryFilingChunkingOperationStatus.COMPLETED
        ):
            raise ValueError("Completed chunk set disappeared during verification")
        source = await self.session.get_one(
            SecFilingDocument, latest.filing_document_id
        )
        yield self._claim_snapshot(latest, source, owns_claim=False)

    async def record_cached_use(
        self, operation_id: UUID, *, verified_parser_version: str | None = None
    ) -> None:
        """Pin the generation and record a verifier only after an actual matching replay."""
        if self.processing_job_id is None and verified_parser_version is None:
            return
        operation = await self.session.get_one(self.model, operation_id)
        if verified_parser_version is not None:
            operation.verified_parser_version = verified_parser_version
        await self._record_job_parser(operation)

    async def publish_replacement(
        self,
        previous: RegulatoryFilingChunkingClaim,
        policy: ChunkingPolicy,
        chunks: Sequence[RegulatoryFilingCreateRequest],
        review: str | None,
        parser_version: str,
    ) -> RegulatoryFilingChunkingClaim:
        """Insert a complete, separately citable generation inside the replay transaction."""
        now = datetime.now(timezone.utc)
        operation = self.model(
            **self._identity(previous.source_document.id, policy),
            generation=previous.generation + 1,
            status=RegulatoryFilingChunkingOperationStatus.RUNNING,
            attempt_count=1,
            claimed_at=now,
            started_at=now,
            claim_token=uuid4(),
            claim_expires_at=now + timedelta(minutes=5),
        )
        self.session.add(operation)
        await self.session.flush()
        await self._write_completed(operation, chunks, review, parser_version, now)
        source = await self.session.get_one(
            SecFilingDocument, operation.filing_document_id
        )
        return self._claim_snapshot(operation, source, owns_claim=False)

    async def fill_missing_citation_spans(
        self, chunks: Sequence[RegulatoryFilingCreateRequest]
    ) -> None:
        """Save citation spans on reused chunks that have none, within this transaction."""
        await RegulatoryFilingChunkRepository(self.session).fill_missing_citation_spans(
            chunks
        )

    async def reusable_chunks(
        self, claim: RegulatoryFilingChunkingClaim
    ) -> list[RegulatoryFilingCreateRequest] | None:
        """Return a complete readable set, or require replay of the immutable source."""
        try:
            chunks = await self.get_chunk_requests(claim.operation_id)
        except ValidationError:
            return None
        return chunks if len(chunks) == claim.chunk_count else None

    async def get_chunk_requests(
        self, operation_id: UUID
    ) -> list[RegulatoryFilingCreateRequest]:
        """Load a completed operation's deterministic chunks in structural order."""

        operation = await self.get(operation_id)
        if (
            operation is None
            or operation.status is not RegulatoryFilingChunkingOperationStatus.COMPLETED
        ):
            raise ValueError(f"Chunking operation {operation_id} is not completed")
        result = await self.session.execute(
            select(RegulatoryFilingChunks)
            .where(RegulatoryFilingChunks.chunking_operation_id == operation_id)
            .order_by(
                RegulatoryFilingChunks.section_path,
                RegulatoryFilingChunks.chunk_index,
            )
        )
        policy = self._policy(operation)
        return [
            RegulatoryFilingCreateRequest(
                chunk_payload=ChunkPayload(
                    chunk_id=chunk.chunk_id,
                    chunk_index=chunk.chunk_index,
                    chunk_content=chunk.chunk_content,
                ),
                chunk_metadata=ChunkMetadata.model_validate(
                    {
                        **(
                            chunk.chunk_metadata
                            if isinstance(chunk.chunk_metadata, dict)
                            else {}
                        ),
                        # These columns supply the section and offsets returned by retrieval.
                        "filing_section": chunk.filing_section,
                        "section_path": chunk.section_path,
                        "start_offset": chunk.start_offset,
                        "end_offset": chunk.end_offset,
                    }
                ),
                chunk_policy=policy,
                citation_spans=chunk.citation_spans,
            )
            for chunk in result.scalars()
        ]

    async def _get_claimed_operation(
        self,
        operation_id: UUID,
        claim_token: UUID | None,
        now: datetime,
    ) -> RegulatoryFilingChunkingOperation:
        """Lock and return the operation when the supplied lease is current."""

        operation = await self.session.scalar(
            select(self.model).where(self.model.id == operation_id).with_for_update()
        )
        if (
            operation is None
            or operation.status is not RegulatoryFilingChunkingOperationStatus.RUNNING
            or operation.claim_token != claim_token
            or operation.claim_expires_at is None
            or operation.claim_expires_at <= now
        ):
            raise StaleChunkingClaimError(
                f"Chunking operation {operation_id} is not owned by this claimant"
            )
        return operation

    async def _get_by_identity(
        self, identity: dict[str, object]
    ) -> RegulatoryFilingChunkingOperation | None:
        """Return an operation by its complete immutable identity."""

        return await self.session.scalar(
            select(self.model)
            .where(*self._identity_conditions(identity))
            .order_by(self.model.generation.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )

    def _identity_conditions(
        self, identity: dict[str, object]
    ) -> list[ColumnElement[bool]]:
        """Build equality predicates for a complete operation identity."""

        return [getattr(self.model, key) == value for key, value in identity.items()]

    @staticmethod
    def _identity(filing_document_id: int, policy: ChunkingPolicy) -> dict[str, object]:
        """Map a resolved policy to its complete durable identity."""

        return {
            "filing_document_id": filing_document_id,
            "chunker_policy_id": policy.policy_id,
            "chunker_policy_version": policy.version,
            "chunker_strategy": policy.strategy.value,
            "chunker_tokenizer": policy.tokenizer,
            "chunker_max_tokens": policy.max_tokens,
            "chunker_overlap_tokens": policy.overlap_tokens,
        }

    @staticmethod
    def _claim_snapshot(
        operation: RegulatoryFilingChunkingOperation,
        source: SecFilingDocument,
        *,
        owns_claim: bool,
    ) -> RegulatoryFilingChunkingClaim:
        """Detach the worker inputs from the claim transaction."""

        return RegulatoryFilingChunkingClaim(
            operation_id=operation.id,
            status=operation.status,
            generation=operation.generation,
            parser_version=operation.parser_version
            if operation.parser_attempt == operation.attempt_count
            else None,
            verified_parser_version=operation.verified_parser_version,
            chunk_count=operation.chunk_count,
            attempt_count=operation.attempt_count,
            claim_token=operation.claim_token if owns_claim else None,
            claim_expires_at=operation.claim_expires_at if owns_claim else None,
            retryable=operation.retryable,
            error_type=operation.error_type,
            error_message=operation.error_message,
            source_document=ChunkingSourceDocument(
                id=source.id,
                object_key=source.object_key,
                content_sha256=source.content_sha256,
                content_length=source.content_length,
                form_type=source.form_type,
                filing_date=source.filing_date,
                source_url=source.source_url,
                cik=source.cik,
                accession_number=source.accession_number,
                document_name=source.document_name,
            ),
        )

    @staticmethod
    def _policy(operation: RegulatoryFilingChunkingOperation) -> ChunkingPolicy:
        """Reconstruct the exact resolved policy persisted by an operation."""

        return ChunkingPolicy(
            policy_id=operation.chunker_policy_id,
            version=operation.chunker_policy_version,
            strategy=operation.chunker_strategy,
            tokenizer=operation.chunker_tokenizer,
            max_tokens=operation.chunker_max_tokens,
            overlap_tokens=operation.chunker_overlap_tokens,
        )
