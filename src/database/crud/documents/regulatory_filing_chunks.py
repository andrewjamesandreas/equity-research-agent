"""Durable persistence for immutable regulatory-filing chunks."""

from collections.abc import Collection, Sequence
from hashlib import sha256
from typing import cast
from uuid import UUID

from sqlalchemy import Table, bindparam, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.regulatory_filings.policies import (
    RegulatoryFilingCreateRequest,
)
from database.crud.base import SqlAlchemyBaseRepository
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunks,
    SecFilingDocument,
)


class RegulatoryFilingChunkRepository(SqlAlchemyBaseRepository[RegulatoryFilingChunks]):
    """Persist immutable regulatory-filing chunk evidence."""

    def __init__(self, session: AsyncSession):
        """Initialize the repository.

        Args:
            session: Async database session used for persistence.
        """
        super().__init__(model=RegulatoryFilingChunks, session=session)

    async def create_or_reuse(
        self,
        requests: Sequence[RegulatoryFilingCreateRequest],
        *,
        operation_id: UUID,
    ) -> list[RegulatoryFilingChunks]:
        """Persist or reuse immutable chunk evidence.

        Args:
            requests: Chunk evidence writes.

        Returns:
            Persisted or equivalent chunk rows in request order.

        Raises:
            ValueError: If a request conflicts with immutable stored evidence.
        """
        if not requests:
            return []
        chunk_ids = [request.chunk_payload.chunk_id for request in requests]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("A chunk write batch cannot contain duplicate chunk IDs")
        for request in requests:
            await self._validate_operation(operation_id, request)

        persisted = []
        async with self.session.begin_nested():
            for request in requests:
                chunk = await self._get_by_chunk_id(request.chunk_payload.chunk_id)
                if chunk is None:
                    chunk = self._chunk_from_request(request, operation_id=operation_id)
                    try:
                        async with self.session.begin_nested():
                            self.session.add(chunk)
                            await self.session.flush()
                    except IntegrityError:
                        chunk = await self._get_by_chunk_id(
                            request.chunk_payload.chunk_id
                        )
                        if chunk is None:
                            raise
                self._ensure_existing_matches_request(
                    chunk, request, operation_id=operation_id
                )
                persisted.append(chunk)
        return persisted

    async def fill_missing_citation_spans(
        self, requests: Sequence[RegulatoryFilingCreateRequest]
    ) -> None:
        """Save projected citation spans on stored chunks that have none.

        This is the only write to an existing chunk. It changes no other column
        and never replaces saved spans, so concurrent fills of one chunk set are
        idempotent. Requests without citation spans are skipped.

        Args:
            requests: Stored chunks carrying the citation spans to save.
        """
        rows = [
            {"target_chunk_id": request.chunk_payload.chunk_id, "spans": spans}
            for request in requests
            if (spans := request.citation_spans) is not None
        ]
        if not rows:
            return
        # Core executemany: one statement updates every chunk by its own bindings.
        table = cast(Table, self.model.__table__)
        await self.session.execute(
            update(table)
            .where(
                table.c.chunk_id == bindparam("target_chunk_id"),
                # Chunks predating saved spans hold SQL NULL; unprojectable ones JSON null.
                or_(
                    table.c.citation_spans.is_(None),
                    func.jsonb_typeof(table.c.citation_spans) == "null",
                ),
            )
            .values(
                citation_spans=bindparam("spans", type_=table.c.citation_spans.type)
            ),
            rows,
        )

    async def get_citation_spans(self, ids: Collection[str]) -> dict[str, dict | None]:
        """Return each chunk's saved citation spans JSON, or None, by chunk ID."""
        query = select(self.model.chunk_id, self.model.citation_spans)
        rows = await self.session.execute(query.where(self.model.chunk_id.in_(ids)))
        return dict(rows.tuples().all())

    async def _get_by_chunk_id(self, chunk_id: str) -> RegulatoryFilingChunks | None:
        """Return immutable chunk evidence by deterministic identity.

        Args:
            chunk_id: Deterministic identity of the filing chunk.

        Returns:
            The matching chunk row, if it exists.
        """
        return (
            await self.session.execute(
                select(self.model).where(self.model.chunk_id == chunk_id)
            )
        ).scalar_one_or_none()

    async def _validate_operation(
        self, operation_id: UUID, request: RegulatoryFilingCreateRequest
    ) -> None:
        """Require chunk evidence to match its operation and source Document."""

        operation = await self.session.get(
            RegulatoryFilingChunkingOperation, operation_id
        )
        source = (
            await self.session.get(SecFilingDocument, operation.filing_document_id)
            if operation is not None
            else None
        )
        metadata = request.chunk_metadata
        policy = request.chunk_policy
        if operation is None or source is None:
            raise ValueError(f"Chunking operation {operation_id} does not exist")
        if (
            metadata.document_id != source.id
            or metadata.document_sha256 != source.content_sha256
        ):
            raise ValueError(
                "Chunk request provenance does not match its SEC Filing Document"
            )
        if (
            operation.chunker_policy_id != policy.policy_id
            or operation.chunker_policy_version != policy.version
            or operation.chunker_strategy != policy.strategy.value
            or operation.chunker_tokenizer != policy.tokenizer
            or operation.chunker_max_tokens != policy.max_tokens
            or operation.chunker_overlap_tokens != policy.overlap_tokens
        ):
            raise ValueError(
                "Chunk request policy does not match its chunking operation"
            )
        if (
            sha256(request.chunk_payload.chunk_content.encode()).hexdigest()
            != metadata.chunk_content_sha256
        ):
            raise ValueError("Chunk content checksum does not match chunk metadata")

    def _chunk_from_request(
        self,
        request: RegulatoryFilingCreateRequest,
        *,
        operation_id: UUID,
    ) -> RegulatoryFilingChunks:
        """Map a request to immutable chunk evidence.

        Args:
            request: Validated chunk write to map to a database row.

        Returns:
            An unpersisted immutable chunk row.
        """
        metadata, payload = request.chunk_metadata, request.chunk_payload
        pages = metadata.document_page or []
        return RegulatoryFilingChunks(
            chunk_id=payload.chunk_id,
            chunking_operation_id=operation_id,
            filing_section=metadata.filing_section.value,
            section_path=metadata.section_path,
            document_page_start=pages[0] if pages else None,
            document_page_end=pages[-1] if pages else None,
            start_offset=metadata.start_offset,
            end_offset=metadata.end_offset,
            chunk_index=payload.chunk_index,
            chunk_content=payload.chunk_content,
            chunk_metadata=metadata.model_dump(mode="json"),
            citation_spans=request.citation_spans,
            chunker_policy_id=request.chunk_policy.policy_id,
            chunker_policy_version=request.chunk_policy.version,
        )

    def _ensure_existing_matches_request(
        self,
        existing: RegulatoryFilingChunks,
        request: RegulatoryFilingCreateRequest,
        *,
        operation_id: UUID,
    ) -> None:
        """Reject a deterministic ID that resolves to different chunk evidence.

        Args:
            existing: Chunk row already stored under the deterministic identity.
            request: Chunk write that attempted to reuse that identity.

        Raises:
            ValueError: If the stored evidence differs from the requested evidence.
        """
        metadata = request.chunk_metadata
        if (
            existing.chunking_operation_id != operation_id
            or existing.filing_section != metadata.filing_section.value
            or existing.section_path != metadata.section_path
            or existing.chunk_index != request.chunk_payload.chunk_index
            or existing.chunk_content != request.chunk_payload.chunk_content
            or existing.start_offset != metadata.start_offset
            or existing.end_offset != metadata.end_offset
            or existing.chunker_policy_id != request.chunk_policy.policy_id
            or existing.chunker_policy_version != request.chunk_policy.version
            or existing.chunk_metadata != metadata.model_dump(mode="json")
        ):
            raise ValueError(
                f"Chunk ID {existing.chunk_id} already exists with different immutable evidence"
            )
