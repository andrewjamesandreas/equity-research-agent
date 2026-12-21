"""Turn parsed SEC filings into token-bounded chunks and orchestrate chunking."""

import asyncio
import logging

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from uuid import UUID

import tiktoken
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.sec_edgar.filing_parsers import (
    ParsedDocument,
    ParsedSection,
    SecFilingHtmlParser,
    filing_parser_for_policy,
)
from app.services.documents.sec_edgar.chunk_citation_spans import (
    with_citation_spans,
)
from app.services.documents.regulatory_filings import policies
from app.external_apis.adapters.object_storage import ObjectStorage
from database.crud.documents import regulatory_filing_chunking_operations
from database.documents.models import RegulatoryFilingChunkingOperationStatus
from database.session import commit_after

_logger = logging.getLogger(__name__)

_NONEMPTY_CHUNK_POLICIES = tuple(
    release.policy
    for release in policies.SEC_PARSER_RELEASES
    if release.requires_nonempty
)


@dataclass(frozen=True)
class ChunkingContext:
    """Immutable evidence needed to turn parsed sections into chunk requests."""

    document_id: int
    document_sha256: str
    filing_report_date: date | None


class SecDocumentChunker:
    """Create token-bounded chunks without crossing parsed section boundaries."""

    _ESTIMATED_BYTES_PER_TOKEN = 4

    def chunk(
        self,
        document: ParsedDocument,
        *,
        context: ChunkingContext,
        policy: policies.ChunkingPolicy,
    ) -> list[policies.RegulatoryFilingCreateRequest]:
        """Create chunk requests, preferring parsed block ends as split points."""

        requests: list[policies.RegulatoryFilingCreateRequest] = []
        for section in document.sections:
            requests.extend(
                self._chunk_section(section, context=context, policy=policy)
            )
        return requests

    def _chunk_section(
        self,
        section: ParsedSection,
        *,
        context: ChunkingContext,
        policy: policies.ChunkingPolicy,
    ) -> list[policies.RegulatoryFilingCreateRequest]:
        text = section.text
        if not text:
            return []

        encoding = self._tokenizer(policy)
        block_end_offsets = self._block_end_offsets(section)
        byte_offsets = self._byte_offsets(text)
        block_end_byte_offsets = tuple(
            byte_offsets[offset] for offset in block_end_offsets
        )
        requests = []
        start_offset = 0
        previous_end_offset = 0
        chunk_index = 0
        while start_offset < len(text):
            end_offset = self._preferred_end_offset(
                text,
                start_offset=start_offset,
                minimum_end_offset=previous_end_offset,
                block_end_offsets=block_end_offsets,
                byte_offsets=byte_offsets,
                block_end_byte_offsets=block_end_byte_offsets,
                max_tokens=policy.max_tokens,
                encoding=encoding,
            )
            content = text[start_offset:end_offset]
            requests.append(
                self._request(
                    content,
                    chunk_index=chunk_index,
                    section=section,
                    start_offset=start_offset,
                    end_offset=end_offset,
                    context=context,
                    policy=policy,
                )
            )
            if end_offset == len(text):
                break
            previous_end_offset = end_offset
            start_offset = self._overlap_start_offset(
                text,
                chunk_start=start_offset,
                chunk_end=end_offset,
                overlap_tokens=policy.overlap_tokens,
                encoding=encoding,
            )
            chunk_index += 1
        return requests

    @staticmethod
    def _block_end_offsets(section: ParsedSection) -> tuple[int, ...]:
        """Return section-text offsets immediately following parsed blocks."""

        block_ends: list[int] = []
        offset = 0
        for block in section.blocks:
            offset += len(block.text)
            block_ends.append(offset)
            offset += 1
        return tuple(block_ends)

    @staticmethod
    def _byte_offsets(text: str) -> tuple[int, ...]:
        """Map each Unicode character boundary in text to its UTF-8 byte offset."""

        offsets = [0]
        for character in text:
            offsets.append(offsets[-1] + len(character.encode()))
        return tuple(offsets)

    @staticmethod
    def _tokenizer(policy: policies.ChunkingPolicy) -> tiktoken.Encoding:
        """Resolve the policy-pinned tokenizer before emitting any chunks."""

        try:
            return tiktoken.get_encoding(policy.tokenizer)
        except ValueError as error:
            raise ValueError(
                f"Unsupported chunk tokenizer: {policy.tokenizer}"
            ) from error

    @classmethod
    def _preferred_end_offset(
        cls,
        text: str,
        *,
        start_offset: int,
        minimum_end_offset: int,
        block_end_offsets: tuple[int, ...],
        byte_offsets: tuple[int, ...],
        block_end_byte_offsets: tuple[int, ...],
        max_tokens: int,
        encoding: tiktoken.Encoding,
    ) -> int:
        """Find a fitting nearby block end before splitting an oversized block.

        Block ends are tried first, then semantic ends inside the next block,
        then the largest fitting token boundary. Each search moves only locally
        from a byte estimate, avoiding a full-item scan for every emitted chunk.
        """

        block_end = cls._fitting_end_offset(
            text,
            start_offset=start_offset,
            minimum_end_offset=minimum_end_offset,
            end_offsets=block_end_offsets,
            end_byte_offsets=block_end_byte_offsets,
            byte_offsets=byte_offsets,
            max_tokens=max_tokens,
            encoding=encoding,
        )
        if block_end is not None:
            return block_end

        first_index = bisect_right(block_end_offsets, minimum_end_offset)
        split_limit = (
            block_end_offsets[first_index]
            if first_index < len(block_end_offsets)
            else len(text)
        )
        semantic_end_offsets = cls._semantic_end_offsets(
            text, start_offset=start_offset, maximum_end_offset=split_limit
        )
        semantic_end = cls._fitting_end_offset(
            text,
            start_offset=start_offset,
            minimum_end_offset=minimum_end_offset,
            end_offsets=semantic_end_offsets,
            end_byte_offsets=tuple(
                byte_offsets[offset] for offset in semantic_end_offsets
            ),
            byte_offsets=byte_offsets,
            max_tokens=max_tokens,
            encoding=encoding,
        )
        if semantic_end is not None:
            return semantic_end
        return cls._largest_fitting_end_offset(
            text,
            start_offset=start_offset,
            minimum_end_offset=minimum_end_offset,
            maximum_end_offset=split_limit,
            max_tokens=max_tokens,
            encoding=encoding,
        )

    @classmethod
    def _fitting_end_offset(
        cls,
        text: str,
        *,
        start_offset: int,
        minimum_end_offset: int,
        end_offsets: tuple[int, ...],
        end_byte_offsets: tuple[int, ...],
        byte_offsets: tuple[int, ...],
        max_tokens: int,
        encoding: tiktoken.Encoding,
    ) -> int | None:
        """Return the last ordered end after the minimum that fits, or None.

        A UTF-8 byte estimate picks the first candidate; the search walks back
        until the slice fits, then extends forward to the last fitting end.
        """

        first_index = bisect_right(end_offsets, minimum_end_offset)
        if first_index >= len(end_offsets):
            return None
        estimated_end_byte = (
            byte_offsets[start_offset] + max_tokens * cls._ESTIMATED_BYTES_PER_TOKEN
        )
        candidate_index = max(
            first_index, bisect_right(end_byte_offsets, estimated_end_byte) - 1
        )
        candidate_index = min(candidate_index, len(end_offsets) - 1)
        while candidate_index >= first_index:
            end_offset = end_offsets[candidate_index]
            if cls._token_count(encoding, text[start_offset:end_offset]) <= max_tokens:
                return cls._extend_to_last_fitting_end_offset(
                    text,
                    start_offset=start_offset,
                    candidate_index=candidate_index,
                    block_end_offsets=end_offsets,
                    max_tokens=max_tokens,
                    encoding=encoding,
                )
            candidate_index -= 1
        return None

    @classmethod
    def _extend_to_last_fitting_end_offset(
        cls,
        text: str,
        *,
        start_offset: int,
        candidate_index: int,
        block_end_offsets: tuple[int, ...],
        max_tokens: int,
        encoding: tiktoken.Encoding,
    ) -> int:
        """Extend locally from a fitting estimated boundary when it remains safe."""

        last_fitting_end = block_end_offsets[candidate_index]
        for end_offset in block_end_offsets[candidate_index + 1 :]:
            if cls._token_count(encoding, text[start_offset:end_offset]) > max_tokens:
                break
            last_fitting_end = end_offset
        return last_fitting_end

    @staticmethod
    def _token_count(encoding: tiktoken.Encoding, text: str) -> int:
        return len(encoding.encode(text))

    @staticmethod
    def _semantic_end_offsets(
        text: str, *, start_offset: int, maximum_end_offset: int
    ) -> tuple[int, ...]:
        """Return semantic split ends inside the current oversized block."""

        return tuple(
            offset
            for offset in range(start_offset + 1, maximum_end_offset)
            if text[offset].isspace() or text[offset - 1] in ".!?;:"
        )

    @classmethod
    def _largest_fitting_end_offset(
        cls,
        text: str,
        *,
        start_offset: int,
        minimum_end_offset: int,
        maximum_end_offset: int,
        max_tokens: int,
        encoding: tiktoken.Encoding,
    ) -> int:
        """Find a Unicode-string end without decoding arbitrary token slices."""

        last_fitting_end = start_offset
        for end_offset in range(start_offset + 1, maximum_end_offset + 1):
            if cls._token_count(encoding, text[start_offset:end_offset]) <= max_tokens:
                last_fitting_end = end_offset
        if last_fitting_end <= minimum_end_offset:
            raise ValueError("max_tokens is too small to encode one Unicode character")
        return last_fitting_end

    @classmethod
    def _overlap_start_offset(
        cls,
        text: str,
        *,
        chunk_start: int,
        chunk_end: int,
        overlap_tokens: int,
        encoding: tiktoken.Encoding,
    ) -> int:
        """Return the maximal tokenizer-bounded suffix of the prior chunk."""

        if overlap_tokens == 0:
            return chunk_end

        low = chunk_start
        high = chunk_end
        while low < high:
            candidate_start = (low + high) // 2
            if (
                cls._token_count(encoding, text[candidate_start:chunk_end])
                <= overlap_tokens
            ):
                high = candidate_start
            else:
                low = candidate_start + 1
        return low

    @staticmethod
    def _request(
        content: str,
        *,
        chunk_index: int,
        section: ParsedSection,
        start_offset: int,
        end_offset: int,
        context: ChunkingContext,
        policy: policies.ChunkingPolicy,
    ) -> policies.RegulatoryFilingCreateRequest:
        content_sha256 = sha256(content.encode()).hexdigest()
        chunk_id_input = (
            f"{context.document_id}:{context.document_sha256}:{section.path}:"
            f"{chunk_index}:{policy.policy_id}:{policy.version}:{policy.strategy.value}:"
            f"{policy.tokenizer}:{policy.max_tokens}:{policy.overlap_tokens}:"
            f"{content_sha256}"
        )
        return policies.RegulatoryFilingCreateRequest(
            chunk_payload=policies.ChunkPayload(
                chunk_id=f"secchunk_{sha256(chunk_id_input.encode()).hexdigest()}",
                chunk_index=chunk_index,
                chunk_content=content,
            ),
            chunk_metadata=policies.ChunkMetadata(
                document_id=context.document_id,
                document_sha256=context.document_sha256,
                filing_section=section.filing_section,
                section_path=section.path,
                part=section.part,
                item=section.item,
                section_heading=section.heading,
                source_anchor=section.source_anchor,
                document_page=None,
                start_offset=start_offset,
                end_offset=end_offset,
                chunk_content_sha256=content_sha256,
                filing_report_date=context.filing_report_date,
            ),
            chunk_policy=policy,
        )


class FilingParseError(ValueError):
    """Verified filing bytes cannot produce a valid Filing Chunk Set."""


class SecFilingChunkingError(Exception):
    """A filing could not be turned into immutable retrieval chunks."""


class UnsupportedChunkingStrategyError(SecFilingChunkingError):
    """The resolved policy names no Document Chunker implementation."""


class FilingDocumentChecksumMismatchError(SecFilingChunkingError):
    """Stored raw bytes differ from their immutable Document checksum or length."""


class ChunkingOperationClaimUnavailableError(SecFilingChunkingError):
    """Another worker owns the operation's current unexpired lease."""


class ChunkingOperationFailedError(SecFilingChunkingError):
    """A prior non-retryable chunking attempt has reached a terminal failure."""


def parse_and_chunk(
    html: str,
    *,
    form_type: str,
    policy: policies.ChunkingPolicy,
    context: ChunkingContext,
) -> tuple[ParsedDocument, list[policies.RegulatoryFilingCreateRequest]]:
    """Parse filing text with the policy's parser and chunk it as production does.

    Applies no usability guards: an empty or duplicate-position chunk set is
    returned as it is, so evaluations can count it. The chunking service
    rejects such sets on top of this function.

    Raises:
        RetiredSecParserError: The policy requires a retired parser release.
        UnsupportedFilingFormError: The parser does not support `form_type`.
        UnsupportedChunkingStrategyError: The policy names no Document Chunker.
    """
    parser = filing_parser_for_policy(policy.policy_id, policy.version)
    document = parser.parse(html, form_type=form_type)
    return document, chunk_parsed_document(document, policy=policy, context=context)


def chunk_parsed_document(
    document: ParsedDocument,
    *,
    policy: policies.ChunkingPolicy,
    context: ChunkingContext,
) -> list[policies.RegulatoryFilingCreateRequest]:
    """Chunk an already parsed filing and attach each chunk's citation spans.

    The chunking half of `parse_and_chunk`, for callers that time or report
    parsing separately. Applies no usability guards.

    Raises:
        UnsupportedChunkingStrategyError: The policy names no Document Chunker.
    """
    if policy.strategy is not policies.ChunkingStrategy.DOCUMENT:
        raise UnsupportedChunkingStrategyError(
            f"Unsupported Document Chunking strategy: {policy.strategy}"
        )
    chunks = SecDocumentChunker().chunk(document, context=context, policy=policy)
    return with_citation_spans(
        document, document_sha256=context.document_sha256, chunks=chunks
    )


@dataclass(frozen=True)
class RegulatoryFilingChunkingResult:
    """Completed Filing Chunk Set and its direct SEC Document provenance."""

    operation_id: UUID
    document_id: int
    document_sha256: str
    source_url: str
    cik: str
    accession_number: str
    document_name: str
    chunking_policy_id: str
    chunking_policy_version: str
    chunks: tuple[policies.RegulatoryFilingCreateRequest, ...]
    reused: bool = False

    @property
    def chunk_count(self) -> int:
        """Return the complete operation-owned chunk count."""

        return len(self.chunks)


class RegulatoryFilingChunkingService:
    """Produce a complete Filing Chunk Set from verified raw Document bytes."""

    def __init__(
        self,
        storage: ObjectStorage,
        operation_repository: (
            regulatory_filing_chunking_operations.RegulatoryFilingChunkingOperationRepository
        ),
        *,
        session: AsyncSession,
    ) -> None:
        """Initialize the whole-document chunking service.

        Args:
            storage: Reads the verified raw Document bytes.
            operation_repository: Stages chunking claims and outcomes.
            session: The session `operation_repository` stages in. Claims and
                outcomes commit as soon as they are written, so no transaction
                stays open while a filing is read or parsed.
        """

        self._storage = storage
        self._operation_repository = operation_repository
        self._session = session

    async def chunk(
        self,
        document_id: int,
        *,
        chunking_policy: policies.ChunkingPolicy,
        lease_duration: timedelta = timedelta(minutes=5),
    ) -> RegulatoryFilingChunkingResult:
        """Claim, parse, and atomically persist one complete Filing Chunk Set."""

        parser = filing_parser_for_policy(
            chunking_policy.policy_id, chunking_policy.version
        )
        try:
            claim = await self._operation_repository.claim(
                document_id,
                chunking_policy,
                lease_duration=lease_duration,
            )
        except Exception:
            await self._session.rollback()
            raise
        await self._session.commit()
        if claim.status is RegulatoryFilingChunkingOperationStatus.COMPLETED:
            return await self._reuse_or_rebuild(claim, chunking_policy, parser)
        if claim.status is RegulatoryFilingChunkingOperationStatus.FAILED:
            message = f"Chunking operation {claim.operation_id} failed permanently"
            if claim.error_type == FilingParseError.__name__ and claim.error_message:
                message = f"{message}: {claim.error_message}"
            raise ChunkingOperationFailedError(message)
        if claim.claim_token is None:
            raise ChunkingOperationClaimUnavailableError(
                f"Chunking operation {claim.operation_id} is already claimed"
            )

        parser_version = None
        try:
            html = await self._read_source(claim.source_document)
            parser_version = parser.parser_version
            chunks, review_detail = self._produce_chunks(claim, chunking_policy, html)
            # A failed write rolls back to its savepoint; commit either way so
            # the failure is recorded in a fresh transaction.
            async with commit_after(self._session, also_on=(Exception,)):
                await self._operation_repository.complete(
                    operation_id=claim.operation_id,
                    claim_token=claim.claim_token,
                    chunks=chunks,
                    review_detail=review_detail,
                    parser_version=parser_version,
                )
        except Exception as error:
            async with commit_after(
                self._session,
                also_on=(
                    regulatory_filing_chunking_operations.StaleChunkingClaimError,
                ),
            ):
                await self._operation_repository.fail(
                    operation_id=claim.operation_id,
                    claim_token=claim.claim_token,
                    error_type=type(error).__name__,
                    error_message=str(error),
                    retryable=self._is_retryable(error),
                    parser_version=parser_version,
                )
            raise
        return self._result(claim, chunking_policy, chunks)

    async def ensure_chunked(
        self,
        document_id: int,
        *,
        chunking_policy: policies.ChunkingPolicy,
        poll_interval_seconds: float = 0.1,
    ) -> RegulatoryFilingChunkingResult:
        """Await a compatible Filing Chunk Set even when another worker owns it."""

        while True:
            try:
                return await self.chunk(document_id, chunking_policy=chunking_policy)
            except ChunkingOperationClaimUnavailableError:
                await asyncio.sleep(poll_interval_seconds)

    async def _read_source(
        self, source: regulatory_filing_chunking_operations.ChunkingSourceDocument
    ) -> str:
        raw = await self._storage.read(source.object_key)
        self._verify_source(source.content_sha256, source.content_length, raw)
        return raw.decode("utf-8")

    async def _reuse_or_rebuild(
        self,
        claim: regulatory_filing_chunking_operations.RegulatoryFilingChunkingClaim,
        policy: policies.ChunkingPolicy,
        parser: SecFilingHtmlParser,
    ) -> RegulatoryFilingChunkingResult:
        repo = self._operation_repository
        version = parser.parser_version
        require_chunks = (
            claim.source_document.form_type == "10-Q"
            or policy in _NONEMPTY_CHUNK_POLICIES
        )
        if claim.verified_by(version, require_chunks=require_chunks):
            saved = await repo.reusable_chunks(claim)
            if saved is not None:
                # Commit the cache hit first so the S3 read and parse below run
                # without an open transaction.
                await repo.record_cached_use(claim.operation_id)
                await self._session.commit()
                # Any saved span means this set was already projected; the rest
                # cannot be. Chunks saved before spans existed have none at all.
                if saved and all(chunk.citation_spans is None for chunk in saved):
                    saved = await self._fill_citation_spans(claim, parser, saved)
                return self._result(claim, policy, saved, reused=True)

        # The replay lock lasts until this transaction ends.
        try:
            result = await self._replay_under_lock(
                claim, policy, parser, require_chunks=require_chunks
            )
        except BaseException:
            await self._session.rollback()
            raise
        await self._session.commit()
        return result

    async def _replay_under_lock(
        self,
        claim: regulatory_filing_chunking_operations.RegulatoryFilingChunkingClaim,
        policy: policies.ChunkingPolicy,
        parser: SecFilingHtmlParser,
        *,
        require_chunks: bool,
    ) -> RegulatoryFilingChunkingResult:
        """Verify or replace a completed set while holding its replay lock.

        The caller ends the transaction, which releases the lock.
        """
        repo = self._operation_repository
        version = parser.parser_version
        async with repo.locked_cache(claim, policy) as latest:
            saved = await repo.reusable_chunks(latest)
            if saved is not None and latest.verified_by(
                version, require_chunks=require_chunks
            ):
                # A concurrent worker already verified or replaced this generation.
                await repo.record_cached_use(latest.operation_id)
                return self._result(latest, policy, saved, reused=True)

            html = await self._read_source(latest.source_document)
            replay, review = self._produce_chunks(latest, policy, html)

            if saved is not None and self._equivalent(replay, saved):
                saved = self._with_replay_spans(saved, replay)
                await repo.fill_missing_citation_spans(saved)
                await repo.record_cached_use(
                    latest.operation_id, verified_parser_version=version
                )
                return self._result(latest, policy, saved, reused=True)

            self._assign_next_generation_ids(replay, latest.generation)
            replacement = await repo.publish_replacement(
                latest, policy, replay, review, version
            )
            return self._result(replacement, policy, replay)

    @staticmethod
    def _assign_next_generation_ids(
        replay: list[policies.RegulatoryFilingCreateRequest], generation: int
    ) -> None:
        """Rename replayed chunks in place with IDs namespaced by the next generation.

        Each generation owns its complete chunk set, including unchanged passages.
        Keep previously published chunk IDs and embeddings intact.
        """
        for chunk in replay:
            payload = chunk.chunk_payload
            identity = f"{payload.chunk_id}:generation:{generation + 1}"
            chunk.chunk_payload = payload.model_copy(
                update={"chunk_id": f"secchunk_{sha256(identity.encode()).hexdigest()}"}
            )

    async def _fill_citation_spans(
        self,
        claim: regulatory_filing_chunking_operations.RegulatoryFilingChunkingClaim,
        parser: SecFilingHtmlParser,
        saved: list[policies.RegulatoryFilingCreateRequest],
    ) -> list[policies.RegulatoryFilingCreateRequest]:
        """Parse the filing once to save citation spans on a verified chunk set.

        Runs after the cache hit commits, so no transaction is open while the
        filing is read and parsed; the spans are saved in a short transaction.
        Reuse does not depend on the source or on this save: if either fails,
        the chunks are reused without spans and span preparation reparses.
        """
        source = claim.source_document
        try:
            html = await self._read_source(source)
            document = parser.parse(html, form_type=source.form_type)
            filled = with_citation_spans(
                document, document_sha256=source.content_sha256, chunks=saved
            )
            try:
                await self._operation_repository.fill_missing_citation_spans(filled)
            except Exception:
                await self._session.rollback()
                raise
            await self._session.commit()
        except Exception:
            _logger.warning(
                "Reusing chunks of %s without citation spans",
                source.accession_number,
                exc_info=True,
            )
            return saved
        return filled

    @staticmethod
    def _with_replay_spans(
        saved: list[policies.RegulatoryFilingCreateRequest],
        replay: list[policies.RegulatoryFilingCreateRequest],
    ) -> list[policies.RegulatoryFilingCreateRequest]:
        """Give saved chunks without spans those of their equivalent replay chunk."""

        def position(chunk: policies.RegulatoryFilingCreateRequest) -> tuple[str, int]:
            return chunk.chunk_metadata.section_path, chunk.chunk_payload.chunk_index

        spans = {position(chunk): chunk.citation_spans for chunk in replay}
        filled = []
        for chunk in saved:
            if chunk.citation_spans is None:
                chunk = chunk.model_copy(
                    update={"citation_spans": spans[position(chunk)]}
                )
            filled.append(chunk)
        return filled

    @staticmethod
    def _equivalent(
        replay: list[policies.RegulatoryFilingCreateRequest],
        saved: list[policies.RegulatoryFilingCreateRequest],
    ) -> bool:
        """Compare actual text, structural positions, offsets and source metadata.

        A repaired generation has separately namespaced chunk IDs.
        """

        def evidence(rows: list[policies.RegulatoryFilingCreateRequest]) -> dict:
            return {
                (c.chunk_metadata.section_path, c.chunk_payload.chunk_index): (
                    c.chunk_metadata,
                    c.chunk_payload.chunk_content,
                )
                for c in rows
            }

        return len(replay) == len(saved) and evidence(replay) == evidence(saved)

    def _produce_chunks(
        self,
        claim: regulatory_filing_chunking_operations.RegulatoryFilingChunkingClaim,
        policy: policies.ChunkingPolicy,
        html: str,
    ) -> tuple[list[policies.RegulatoryFilingCreateRequest], str | None]:
        """Parse verified filing text into checked chunks that carry their structure."""

        source = claim.source_document
        document, chunks = parse_and_chunk(
            html,
            form_type=source.form_type,
            policy=policy,
            context=ChunkingContext(
                document_id=source.id,
                document_sha256=source.content_sha256,
                filing_report_date=source.filing_date,
            ),
        )

        identity = f"{source.accession_number} ({policy.policy_id}/{policy.version})"
        self._require_usable_chunk_set(identity, source.form_type, policy, chunks)
        return chunks, self._single_section_review_detail(
            identity, source.form_type, document
        )

    @staticmethod
    def _require_usable_chunk_set(
        identity: str,
        form_type: str,
        policy: policies.ChunkingPolicy,
        chunks: list[policies.RegulatoryFilingCreateRequest],
    ) -> None:
        """Raise FilingParseError for a required-but-empty set or a repeated position."""
        if form_type == "10-Q" and not chunks:
            raise FilingParseError(
                f"{identity}: no sections yielded chunks in the quarterly filing"
            )
        if not chunks and policy in _NONEMPTY_CHUNK_POLICIES:
            raise FilingParseError(
                f"{identity}: no sections yielded chunks in the {form_type} filing"
            )
        positions: set[tuple[str, int]] = set()
        for chunk in chunks:
            position = (
                chunk.chunk_metadata.section_path,
                chunk.chunk_payload.chunk_index,
            )
            if position in positions:
                raise FilingParseError(
                    f"{identity}: duplicate chunk position {position}"
                )
            positions.add(position)

    @staticmethod
    def _single_section_review_detail(
        identity: str, form_type: str, document: ParsedDocument
    ) -> str | None:
        """Flag a 10-Q whose contents list several Items but parsed as one section."""
        contents_count = document.largest_contents_table_item_count
        if form_type == "10-Q" and len(document.sections) == 1 and contents_count >= 2:
            return (
                f"{identity}: contents lists {contents_count} distinct Item numbers; "
                f"only one section recovered ({document.sections[0].path})"
            )
        return None

    @staticmethod
    def _verify_source(
        expected_sha256: str, expected_length: int, raw_bytes: bytes
    ) -> None:
        """Verify raw object length and checksum before parsing begins."""

        if (
            len(raw_bytes) != expected_length
            or sha256(raw_bytes).hexdigest() != expected_sha256
        ):
            raise FilingDocumentChecksumMismatchError(
                "SEC Filing Document bytes do not match the recorded checksum and length"
            )

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        """Classify deterministic source and policy failures as non-retryable."""

        return not isinstance(
            error,
            (
                FilingDocumentChecksumMismatchError,
                UnicodeDecodeError,
                UnsupportedChunkingStrategyError,
                ValueError,
            ),
        )

    @staticmethod
    def _result(
        claim: regulatory_filing_chunking_operations.RegulatoryFilingChunkingClaim,
        policy: policies.ChunkingPolicy,
        chunks: list[policies.RegulatoryFilingCreateRequest],
        *,
        reused: bool = False,
    ) -> RegulatoryFilingChunkingResult:
        """Build a provenance-complete result from a detached claim snapshot."""

        source = claim.source_document
        return RegulatoryFilingChunkingResult(
            operation_id=claim.operation_id,
            document_id=source.id,
            document_sha256=source.content_sha256,
            source_url=source.source_url,
            cik=source.cik,
            accession_number=source.accession_number,
            document_name=source.document_name,
            chunking_policy_id=policy.policy_id,
            chunking_policy_version=policy.version,
            chunks=tuple(chunks),
            reused=reused,
        )
