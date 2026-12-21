"""Integration tests for policy-specific filing-chunk embedding persistence."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.domain.sec_filings import CreateSecFilingDocument
from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingMetadata,
    SelectedFilingDocument,
)
from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingResult
from app.services.documents.sec_edgar.embeddings import (
    DatabaseEmbeddingClaimRenewer,
    SecFilingEmbeddingService,
)
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    ChunkMetadata,
    ChunkPayload,
    EmbeddingPolicy,
    FilingSection,
    RegulatoryFilingCreateRequest,
    RetrievalFilters,
)
from claim_helpers import complete_embeddings, fail_embeddings
from database.crud.documents import (
    regulatory_filing_chunk_embeddings as embedding_repository_module,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
    StaleEmbeddingClaimError,
)
from database.crud.documents.regulatory_filing_chunking_operations import (
    RegulatoryFilingChunkingOperationRepository,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.accounts.models import UserTable
from database.documents.models import (
    RegulatoryFilingChunkEmbedding,
    RegulatoryFilingChunkEmbeddingStatus,
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecFilingDocument,
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy


EMBEDDING_POLICY = EmbeddingPolicy(
    policy_id="sentence_transformers",
    version="v1",
    model="all-MiniLM-L6-v2",
    model_revision="2026-01-01",
    embedding_dimension=384,
    normalization=False,
)

INTEGRATION_POLICY = EMBEDDING_POLICY.model_copy(
    update={"model": "deterministic-test-model", "embedding_dimension": 3}
)


class DeterministicEmbeddingAdapter:
    """In-process embedding provider with controllable ordered output."""

    def __init__(
        self, vectors: list[list[float]] | None = None, error: Exception | None = None
    ) -> None:
        self._vectors = vectors or []
        self._error = error
        self.calls: list[tuple[list[str], EmbeddingPolicy]] = []

    async def embed(
        self, texts: list[str], *, policy: EmbeddingPolicy
    ) -> list[list[float]]:
        self.calls.append((texts, policy))
        if self._error is not None:
            raise self._error
        return self._vectors


async def _document(
    get_session,
    *,
    chunk_id: str = "secchunk_8a99bc5d",
    cik: str = "0000320193",
    accession_number: str = "0000320193-25-000001",
    form_type: str = "10-K",
    filing_date: date = date(2025, 2, 1),
):
    source_sha = sha256(f"source-{chunk_id}".encode()).hexdigest()
    return await SecFilingDocumentRepository(get_session).create_or_get(
        CreateSecFilingDocument(
            cik=cik,
            accession_number=accession_number,
            document_name=f"{chunk_id}.htm",
            form_type=form_type,
            filing_date=filing_date,
            object_key=f"documents/sec_edgar/{chunk_id}.htm",
            object_uri=f"s3://investment-agent/documents/sec_edgar/{chunk_id}.htm",
            content_sha256=source_sha,
            content_length=100,
            content_type="text/html",
            source_url=f"https://www.sec.gov/Archives/{chunk_id}.htm",
            downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
            submission_metadata={"primaryDocument": f"{chunk_id}.htm"},
        )
    )


async def _complete_operation(get_session, source, requests):
    repository = RegulatoryFilingChunkingOperationRepository(get_session)
    claim = await repository.claim(
        source.id, CHUNKING_POLICY, lease_duration=timedelta(minutes=5)
    )
    await repository.complete(
        operation_id=claim.operation_id,
        claim_token=claim.claim_token,
        chunks=requests,
        parser_version=CURRENT_SEC_PARSER_RELEASE.parser_id,
    )
    return claim.operation_id


async def _persist_chunk(get_session) -> RegulatoryFilingCreateRequest:
    result = await _persist_chunks(
        get_session,
        ("secchunk_8a99bc5d", "Apple's business depends on continued innovation."),
    )
    return result.chunks[0]


async def _persist_chunks(
    get_session, *chunk_ids_and_text: tuple[str, str]
) -> RegulatoryFilingChunkingResult:
    source = await _document(get_session)
    requests = tuple(
        RegulatoryFilingCreateRequest(
            chunk_payload=ChunkPayload(
                chunk_id=chunk_id, chunk_index=index, chunk_content=chunk_content
            ),
            chunk_metadata=ChunkMetadata(
                document_id=source.id,
                document_sha256=source.content_sha256,
                filing_section=FilingSection.BUSINESS,
                section_path="part_i/item_1",
                part="I",
                item="1",
                section_heading="Business",
                source_anchor="item-1",
                document_page=None,
                start_offset=index * 100,
                end_offset=index * 100 + len(chunk_content),
                chunk_content_sha256=sha256(chunk_content.encode()).hexdigest(),
                filing_report_date=date(2024, 12, 28),
            ),
            chunk_policy=CHUNKING_POLICY,
        )
        for index, (chunk_id, chunk_content) in enumerate(chunk_ids_and_text)
    )
    operation_id = await _complete_operation(get_session, source, requests)
    return RegulatoryFilingChunkingResult(
        operation_id=operation_id,
        document_id=source.id,
        document_sha256=source.content_sha256,
        source_url=source.source_url,
        cik=source.cik,
        accession_number=source.accession_number,
        document_name=source.document_name,
        chunking_policy_id=CHUNKING_POLICY.policy_id,
        chunking_policy_version=CHUNKING_POLICY.version,
        chunks=requests,
    )


async def _persist_retrieval_chunk(
    get_session,
    *,
    chunk_id: str,
    cik: str,
    accession_number: str,
    form_type: str,
    filing_date: date,
    filing_section: FilingSection,
) -> tuple[RegulatoryFilingCreateRequest, int, UUID]:
    source = await _document(
        get_session,
        chunk_id=chunk_id,
        cik=cik,
        accession_number=accession_number,
        form_type=form_type,
        filing_date=filing_date,
    )
    content = f"retrieval content for {chunk_id}"
    request = RegulatoryFilingCreateRequest(
        chunk_payload=ChunkPayload(
            chunk_id=chunk_id, chunk_index=0, chunk_content=content
        ),
        chunk_metadata=ChunkMetadata(
            document_id=source.id,
            document_sha256=source.content_sha256,
            filing_section=filing_section,
            section_path="part_i/item_1",
            part="I",
            item="1",
            section_heading=f"{filing_section.value} heading",
            source_anchor=f"{chunk_id}-anchor",
            document_page=None,
            start_offset=0,
            end_offset=len(content),
            chunk_content_sha256=sha256(content.encode()).hexdigest(),
            filing_report_date=filing_date,
        ),
        chunk_policy=CHUNKING_POLICY,
    )
    operation_id = await _complete_operation(get_session, source, [request])
    return request, source.id, operation_id


async def test_get_multi_returns_only_exact_policy_rows(get_session) -> None:
    request = await _persist_chunk(get_session)
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    await repository.create_or_reuse(request.chunk_payload.chunk_id, EMBEDDING_POLICY)

    embeddings = await repository.get_multi(
        chunk_ids=[
            request.chunk_payload.chunk_id,
            "missing",
            request.chunk_payload.chunk_id,
        ],
        embedding_policy=EMBEDDING_POLICY,
    )
    assert [embedding.chunk_id for embedding in embeddings] == [
        request.chunk_payload.chunk_id
    ]
    assert (
        await repository.get_multi(
            chunk_ids=[request.chunk_payload.chunk_id],
            embedding_policy=EMBEDDING_POLICY.model_copy(update={"version": "v2"}),
        )
        == []
    )


@pytest.mark.asyncio
async def test_embedding_claim_is_exclusive_until_expiry_and_fences_stale_completion(
    get_session,
) -> None:
    await _persist_chunks(get_session, ("leased", "durable text"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    await repository.create_or_reuse("leased", INTEGRATION_POLICY)
    claimed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    first = await repository.claim_batch(
        embedding_policy=INTEGRATION_POLICY,
        limit=1,
        lease_duration=timedelta(minutes=5),
        now=claimed_at,
    )
    competing = await repository.claim_batch(
        embedding_policy=INTEGRATION_POLICY,
        limit=1,
        lease_duration=timedelta(minutes=5),
        now=claimed_at + timedelta(minutes=1),
    )
    replacement = await repository.claim_batch(
        embedding_policy=INTEGRATION_POLICY,
        limit=1,
        lease_duration=timedelta(minutes=5),
        now=claimed_at + timedelta(minutes=6),
    )

    assert [claim.chunk_id for claim in first] == ["leased"]
    assert competing == []
    assert replacement[0].claim_token != first[0].claim_token
    with pytest.raises(RuntimeError, match="not owned"):
        await repository.complete_claimed(
            embedding_policy=INTEGRATION_POLICY,
            vectors_by_chunk_id={"leased": [1.0, 0.0, 0.0]},
            claim_tokens_by_chunk_id={"leased": first[0].claim_token},
            now=claimed_at + timedelta(minutes=6),
        )


@pytest.mark.asyncio
async def test_embedding_materialization_is_idempotent(get_session) -> None:
    chunks = await _persist_chunks(
        get_session, ("chunk-one", "first"), ("chunk-two", "second")
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    adapter = DeterministicEmbeddingAdapter([[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]])
    service = SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        adapter,
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    )

    first = await service.create_embeddings(chunks)
    first_snapshot = {
        embedding.chunk_id: (
            embedding.id,
            embedding.embedding_vector,
            embedding.embedding_status,
            embedding.embedded_at,
        )
        for embedding in first
    }
    second = await service.create_embeddings(chunks)
    persisted = await repository.get_multi(
        chunk_ids=["chunk-one", "chunk-two"], embedding_policy=INTEGRATION_POLICY
    )

    assert [embedding.chunk_id for embedding in first] == ["chunk-one", "chunk-two"]
    assert second == []
    assert adapter.calls == [(["first", "second"], INTEGRATION_POLICY)]
    assert len(persisted) == 2
    assert {
        embedding.chunk_id: (
            embedding.id,
            embedding.embedding_vector,
            embedding.embedding_status,
            embedding.embedded_at,
        )
        for embedding in persisted
    } == first_snapshot
    assert [(row.chunk_id, row.embedding_vector) for row in persisted] == [
        ("chunk-one", [0.1, 0.2, 0.3]),
        ("chunk-two", [0.4, 0.5, 0.6]),
    ]
    assert all(
        row.embedding_status == RegulatoryFilingChunkEmbeddingStatus.COMPLETED
        and row.embedded_at is not None
        for row in persisted
    )


@pytest.mark.asyncio
async def test_embedding_materialization_only_processes_pending_and_missing_rows(
    get_session,
) -> None:
    chunks = await _persist_chunks(
        get_session,
        ("completed", "already complete"),
        ("pending", "needs embedding"),
        ("missing", "also needs embedding"),
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    completed = await repository.create_or_reuse("completed", INTEGRATION_POLICY)
    await complete_embeddings(
        repository,
        INTEGRATION_POLICY,
        {"completed": [9.0, 8.0, 7.0]},
    )
    completed_timestamp = completed.embedded_at
    await repository.create_or_reuse("pending", INTEGRATION_POLICY)
    adapter = DeterministicEmbeddingAdapter([[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]])

    completed_rows = await SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        adapter,
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    rows = {
        row.chunk_id: row
        for row in await repository.get_multi(
            chunk_ids=["completed", "pending", "missing"],
            embedding_policy=INTEGRATION_POLICY,
        )
    }

    assert {row.chunk_id for row in completed_rows} == {"pending", "missing"}
    assert adapter.calls == [
        (["needs embedding", "also needs embedding"], INTEGRATION_POLICY)
    ]
    assert rows["completed"].embedding_vector == [9.0, 8.0, 7.0]
    assert rows["completed"].embedded_at == completed_timestamp
    assert all(
        rows[chunk_id].embedding_status
        == RegulatoryFilingChunkEmbeddingStatus.COMPLETED
        for chunk_id in ("pending", "missing")
    )


@pytest.mark.asyncio
async def test_embedding_adapter_failure_is_durable_without_nul_or_api_key(
    get_session,
) -> None:
    chunks = await _persist_chunks(
        get_session, ("chunk-one", "first"), ("chunk-two", "second")
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    service = SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        DeterministicEmbeddingAdapter(
            error=RuntimeError("provider\x00 unavailable: /embed?apikey=SECRET")
        ),
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    )

    with pytest.raises(RuntimeError, match="provider\x00 unavailable"):
        await service.create_embeddings(chunks)

    failed = await repository.get_multi(
        chunk_ids=["chunk-one", "chunk-two"], embedding_policy=INTEGRATION_POLICY
    )
    assert all(
        row.embedding_status == RegulatoryFilingChunkEmbeddingStatus.FAILED
        and row.embedding_vector is None
        and row.embedded_at is None
        and row.embedding_error_type == "RuntimeError"
        and row.embedding_error_message
        == "provider unavailable: /embed?apikey=[REDACTED]"
        for row in failed
    )


@pytest.mark.asyncio
async def test_model_upgrade_keeps_policy_representations_isolated(get_session) -> None:
    chunks = await _persist_chunks(
        get_session, ("chunk-one", "first"), ("chunk-two", "second")
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    chunk_snapshot = [
        (row.chunk_id, row.chunk_content, row.chunk_index)
        for row in (
            await get_session.execute(
                select(RegulatoryFilingChunks).order_by(RegulatoryFilingChunks.chunk_id)
            )
        ).scalars()
    ]
    upgraded_policy = INTEGRATION_POLICY.model_copy(
        update={"model_revision": "2026-02-01", "embedding_dimension": 2}
    )
    await SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        DeterministicEmbeddingAdapter([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]),
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    await SecFilingEmbeddingService(
        repository,
        upgraded_policy,
        DeterministicEmbeddingAdapter([[0.0, 1.0], [1.0, 0.0]]),
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)

    v1_rows = await repository.get_multi(
        chunk_ids=["chunk-one", "chunk-two"], embedding_policy=INTEGRATION_POLICY
    )
    v2_rows = await repository.get_multi(
        chunk_ids=["chunk-one", "chunk-two"], embedding_policy=upgraded_policy
    )
    stored_chunks = [
        (row.chunk_id, row.chunk_content, row.chunk_index)
        for row in (
            await get_session.execute(
                select(RegulatoryFilingChunks).order_by(RegulatoryFilingChunks.chunk_id)
            )
        ).scalars()
    ]

    assert stored_chunks == chunk_snapshot
    assert len(v1_rows) == len(v2_rows) == 2
    assert [row.embedding_vector for row in v1_rows] == [
        [1.0, 0.0, 0.0],
        [0.0, 1.0, 0.0],
    ]
    assert [row.embedding_vector for row in v2_rows] == [[0.0, 1.0], [1.0, 0.0]]


@pytest.mark.asyncio
@pytest.mark.parametrize("search_method", ["semantic", "keyword"])
async def test_prepared_search_applies_eligibility_filters_ranking_and_citations(
    get_session,
    search_method,
) -> None:
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    candidates = {
        "base": await _persist_retrieval_chunk(
            get_session,
            chunk_id="base",
            cik="0000000001",
            accession_number="0000000001-25-000001",
            form_type="10-K",
            filing_date=date(2025, 1, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "cik": await _persist_retrieval_chunk(
            get_session,
            chunk_id="cik",
            cik="0000000002",
            accession_number="0000000002-25-000002",
            form_type="10-K",
            filing_date=date(2025, 2, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "accession": await _persist_retrieval_chunk(
            get_session,
            chunk_id="accession",
            cik="0000000001",
            accession_number="0000000001-25-000003",
            form_type="10-K",
            filing_date=date(2025, 2, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "form": await _persist_retrieval_chunk(
            get_session,
            chunk_id="form",
            cik="0000000001",
            accession_number="0000000001-25-000004",
            form_type="10-Q",
            filing_date=date(2025, 2, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "section": await _persist_retrieval_chunk(
            get_session,
            chunk_id="section",
            cik="0000000001",
            accession_number="0000000001-25-000005",
            form_type="10-K",
            filing_date=date(2025, 2, 1),
            filing_section=FilingSection.RISK_FACTORS,
        ),
        "future": await _persist_retrieval_chunk(
            get_session,
            chunk_id="future",
            cik="0000000001",
            accession_number="0000000001-26-000006",
            form_type="10-K",
            filing_date=date(2026, 1, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "pending_embedding": await _persist_retrieval_chunk(
            get_session,
            chunk_id="pending-embedding",
            cik="0000000003",
            accession_number="0000000003-25-000007",
            form_type="10-K",
            filing_date=date(2025, 1, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "failed_embedding": await _persist_retrieval_chunk(
            get_session,
            chunk_id="failed-embedding",
            cik="0000000003",
            accession_number="0000000003-25-000008",
            form_type="10-K",
            filing_date=date(2025, 1, 1),
            filing_section=FilingSection.BUSINESS,
        ),
        "failed-operation": await _persist_retrieval_chunk(
            get_session,
            chunk_id="failed-operation",
            cik="0000000003",
            accession_number="0000000003-25-000009",
            form_type="10-K",
            filing_date=date(2025, 1, 1),
            filing_section=FilingSection.BUSINESS,
        ),
    }
    vectors = {
        "base": [1.0, 0.0, 0.0],
        "cik": [1.0, 0.0, 0.0],
        "accession": [0.9, 0.1, 0.0],
        "form": [0.8, 0.2, 0.0],
        "section": [0.7, 0.3, 0.0],
        "future": [0.6, 0.4, 0.0],
        "failed-operation": [1.0, 0.0, 0.0],
    }
    for chunk_id, vector in vectors.items():
        await repository.create_or_reuse(chunk_id, INTEGRATION_POLICY)
        await complete_embeddings(repository, INTEGRATION_POLICY, {chunk_id: vector})
    await repository.create_or_reuse("pending-embedding", INTEGRATION_POLICY)
    await repository.create_or_reuse("failed-embedding", INTEGRATION_POLICY)
    await fail_embeddings(repository, INTEGRATION_POLICY, ["failed-embedding"])
    failed_operation = await get_session.get(
        RegulatoryFilingChunkingOperation, candidates["failed-operation"][2]
    )
    failed_operation.status = RegulatoryFilingChunkingOperationStatus.FAILED
    failed_operation.retryable = False
    failed_operation.error_type = "RuntimeError"
    failed_operation.error_message = "chunking failed"
    failed_operation.chunk_count = None
    await get_session.flush()

    async def search(**kwargs):
        """Run the selected search method over the integration-test candidates.

        Args:
            **kwargs: Search policy, result limit, filters, and semantic vector.

        Returns:
            Ranked citations from the real PostgreSQL repository.
        """
        scope = {
            "document_ids": tuple(candidate[1] for candidate in candidates.values()),
            "operation_ids": tuple(candidate[2] for candidate in candidates.values()),
        }
        if search_method == "semantic":
            return await repository.similarity_search_prepared(**scope, **kwargs)
        kwargs.pop("query_embedding")
        return await repository.keyword_search_prepared(
            **scope, query_text="retrieving", **kwargs
        )

    results = await search(
        query_embedding=[1.0, 0.0, 0.0], embedding_policy=INTEGRATION_POLICY, top_k=2
    )

    assert [result.chunk_id for result in results] == (
        ["base", "cik"] if search_method == "semantic" else ["accession", "base"]
    )
    assert results[0].score > 0
    if search_method == "semantic":
        assert results[0].score == pytest.approx(1.0)
    base = next(result for result in results if result.chunk_id == "base")
    request, document_id, operation_id = candidates["base"]
    assert (base.content, base.document_id, base.filing_section) == (
        request.chunk_payload.chunk_content,
        document_id,
        FilingSection.BUSINESS,
    )
    assert (base.section_heading, base.source_anchor) == (
        "business heading",
        "base-anchor",
    )
    assert (base.source_url, base.cik, base.accession_number) == (
        "https://www.sec.gov/Archives/base.htm",
        "0000000001",
        "0000000001-25-000001",
    )
    assert (base.document_name, base.form_type, base.filing_date) == (
        "base.htm",
        "10-K",
        date(2025, 1, 1),
    )
    assert (base.operation_id, base.document_sha256) == (
        operation_id,
        request.chunk_metadata.document_sha256,
    )

    filters_and_expected = (
        (RetrievalFilters(accession_number="0000000001-25-000003"), ["accession"]),
        (RetrievalFilters(form_type="10-Q"), ["form"]),
        (RetrievalFilters(filing_section=FilingSection.RISK_FACTORS), ["section"]),
    )
    for filters, expected in filters_and_expected:
        filtered = await search(
            query_embedding=[1.0, 0.0, 0.0],
            embedding_policy=INTEGRATION_POLICY,
            top_k=10,
            filters=filters,
        )
        assert [result.chunk_id for result in filtered] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("search_method", ["semantic", "keyword"])
async def test_selected_search_isolates_jobs_before_ranking(
    get_session,
    search_method,
) -> None:
    """A higher-scoring shared-corpus chunk cannot escape a job's selection."""
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    selected = await _persist_retrieval_chunk(
        get_session,
        chunk_id="selected",
        cik="0000000001",
        accession_number="0000000001-25-000001",
        form_type="10-K",
        filing_date=date(2025, 1, 1),
        filing_section=FilingSection.BUSINESS,
    )
    await _persist_retrieval_chunk(
        get_session,
        chunk_id="outside",
        cik="0000000002",
        accession_number="0000000002-25-000002",
        form_type="10-K",
        filing_date=date(2025, 1, 1),
        filing_section=FilingSection.BUSINESS,
    )
    for chunk_id, vector in (
        ("selected", [0.9, 0.1, 0.0]),
        ("outside", [1.0, 0.0, 0.0]),
    ):
        await repository.create_or_reuse(chunk_id, INTEGRATION_POLICY)
        await complete_embeddings(repository, INTEGRATION_POLICY, {chunk_id: vector})

    owner = UserTable(
        username=f"sec-job-{uuid4().hex[:8]}",
        email=f"sec-job-{uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    get_session.add(owner)
    await get_session.flush()
    jobs = SecFilingProcessingJobRepository(get_session)
    job = await jobs.create_pending_job(
        "AAPL",
        filing_selection_policy={"as_of": "2025-01-01"},
        chunking_policy=CHUNKING_POLICY,
        embedding_policy=INTEGRATION_POLICY,
        owner_user_id=owner.id,
    )
    await jobs.claim_pending_job(job.id)
    request, document_id, _operation_id = selected
    selection = SelectedFilingDocument(
        identity=FilingDocumentIdentity(
            "0000000001", "0000000001-25-000001", "selected.htm"
        ),
        filing_metadata=FilingMetadata("10-K", "2025-01-01"),
    )
    await jobs.record_selected(job.id, [selection])
    document = await get_session.get(SecFilingDocument, document_id)
    await jobs.associate_documents(job.id, [document])
    await jobs.complete(
        job.id,
        selected_document_count=1,
        processed_document_count=1,
        chunk_count=1,
        embedding_count=1,
    )

    options = dict(
        processing_job_id=job.id,
        chunking_policy=CHUNKING_POLICY,
        embedding_policy=INTEGRATION_POLICY,
        top_k=10,
    )

    async def search(**overrides):
        request = {**options, **overrides}
        if search_method == "keyword":
            return await repository.keyword_search_selected(
                query_text="content", **request
            )
        return await repository.similarity_search_selected(
            query_embedding=[1.0, 0.0, 0.0], **request
        )

    results = await search()

    assert [chunk.chunk_id for chunk in results] == ["selected"]
    assert results[0].embedding_model == INTEGRATION_POLICY.model
    assert [chunk.chunk_id for chunk in await search(top_k=1)] == ["selected"]
    for filters in (
        RetrievalFilters(form_type="10-Q"),
        RetrievalFilters(filing_section=FilingSection.RISK_FACTORS),
        RetrievalFilters(accession_number="0000000002-25-000002"),
    ):
        assert await search(filters=filters) == []
    assert (
        await search(
            chunking_policy=CHUNKING_POLICY.model_copy(update={"max_tokens": 800})
        )
        == []
    )
    assert (
        await search(
            embedding_policy=INTEGRATION_POLICY.model_copy(
                update={"model_revision": "other"}
            )
        )
        == []
    )
    if search_method == "keyword":
        assert (
            await repository.keyword_search_selected(query_text="unfindable", **options)
            == []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("search_method", ["semantic", "keyword"])
@pytest.mark.parametrize(
    "embedding_changes",
    [
        {"policy_id": "other"},
        {"version": "other"},
        {"model": "other"},
        {"model_revision": "other"},
        {"embedding_dimension": 4},
        {"normalization": True},
    ],
)
async def test_prepared_similarity_search_excludes_other_documents_operations_and_embeddings(
    get_session,
    search_method,
    embedding_changes,
) -> None:
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    selected = await _persist_retrieval_chunk(
        get_session,
        chunk_id="prepared-selected",
        cik="0000000001",
        accession_number="0000000001-25-000001",
        form_type="10-K",
        filing_date=date(2025, 1, 1),
        filing_section=FilingSection.BUSINESS,
    )
    outside = await _persist_retrieval_chunk(
        get_session,
        chunk_id="prepared-outside",
        cik="0000000002",
        accession_number="0000000002-25-000002",
        form_type="10-K",
        filing_date=date(2025, 1, 1),
        filing_section=FilingSection.BUSINESS,
    )
    for chunk_id, vector in (
        ("prepared-selected", [0.9, 0.1, 0.0]),
        ("prepared-outside", [1.0, 0.0, 0.0]),
    ):
        await repository.create_or_reuse(chunk_id, INTEGRATION_POLICY)
        await complete_embeddings(repository, INTEGRATION_POLICY, {chunk_id: vector})
    other_policy = INTEGRATION_POLICY.model_copy(update=embedding_changes)
    await repository.create_or_reuse("prepared-selected", other_policy)
    await complete_embeddings(
        repository,
        other_policy,
        {"prepared-selected": [1.0] + [0.0] * (other_policy.embedding_dimension - 1)},
    )

    async def search(document_ids, operation_ids):
        if search_method == "keyword":
            return await repository.keyword_search_prepared(
                document_ids=document_ids,
                operation_ids=operation_ids,
                query_text="retrieval",
                embedding_policy=INTEGRATION_POLICY,
                top_k=10,
            )
        return await repository.similarity_search_prepared(
            document_ids=document_ids,
            operation_ids=operation_ids,
            query_embedding=[1.0, 0.0, 0.0],
            embedding_policy=INTEGRATION_POLICY,
            top_k=10,
        )

    results = await search((selected[1],), (selected[2],))
    assert [result.chunk_id for result in results] == ["prepared-selected"]
    assert results[0].score < 1.0
    assert await search((outside[1],), (selected[2],)) == []
    assert await search((selected[1],), (outside[2],)) == []


async def test_prepared_keyword_search_matches_stems_ranks_ties_and_preserves_citations(
    get_session,
) -> None:
    """Verify stemming, relevance, stable ties, limits, and full citation parity.

    Args:
        get_session: Isolated PostgreSQL session for persisting eligible chunks.
    """
    chunks = await _persist_chunks(
        get_session,
        ("keyword-b", "We license products."),
        ("keyword-a", "We license products."),
        ("keyword-relevant", "License license license products."),
        ("keyword-unmatched", "We manufacture devices."),
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    await SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        DeterministicEmbeddingAdapter([[1.0, 0.0, 0.0]] * 4),
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    options = dict(
        document_ids=(chunks.document_id,),
        operation_ids=(chunks.operation_id,),
        embedding_policy=INTEGRATION_POLICY,
        text_search_config="english",
        top_k=3,
    )

    results = await repository.keyword_search_prepared(
        query_text="licensing", **options
    )
    assert [result.chunk_id for result in results] == [
        "keyword-relevant",
        "keyword-a",
        "keyword-b",
    ]
    assert results[0].score > results[1].score > 0
    assert results[1].score == results[2].score
    semantic = await repository.similarity_search_prepared(
        document_ids=options["document_ids"],
        operation_ids=options["operation_ids"],
        embedding_policy=INTEGRATION_POLICY,
        query_embedding=[1.0, 0.0, 0.0],
        top_k=4,
    )
    citations = {
        result.chunk_id: result.model_dump(exclude={"score"}) for result in semantic
    }
    assert all(
        result.model_dump(exclude={"score"}) == citations[result.chunk_id]
        for result in results
    )
    assert (
        len(
            await repository.keyword_search_prepared(
                query_text="license", **{**options, "top_k": 1}
            )
        )
        == 1
    )
    assert (
        await repository.keyword_search_prepared(query_text="unfindable", **options)
        == []
    )
    assert (
        await repository.keyword_search_prepared(query_text="the and", **options) == []
    )
    assert (
        await repository.keyword_search_prepared(
            query_text="'; DROP TABLE documents; --", **options
        )
        == []
    )


async def test_keyword_alternatives_match_any_entry_with_one_shared_result_limit(
    get_session,
) -> None:
    chunks = await _persist_chunks(
        get_session,
        ("alternative-maturities", "Maturities occur in 2028."),
        ("alternative-term", "Term debt remains outstanding."),
        ("alternative-paper", "Commercial paper matures next year."),
        ("alternative-loans", "Loans are payable."),
        ("alternative-principal", "Principal payments are scheduled."),
        ("alternative-partial-commercial", "Commercial activity is growing."),
        ("alternative-partial-paper", "Printing paper is used."),
        ("alternative-unmatched", "Net sales increased."),
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    await SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        DeterministicEmbeddingAdapter([[1.0, 0.0, 0.0]] * 8),
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    options = dict(
        document_ids=(chunks.document_id,),
        operation_ids=(chunks.operation_id,),
        embedding_policy=INTEGRATION_POLICY,
        text_search_config="english",
        top_k=20,
    )
    alternatives = (
        "maturities",
        "term debt",
        "commercial paper",
        "loans",
        "principal payments",
    )
    results = await repository.keyword_search_prepared(
        query_text=alternatives, **options
    )
    assert {result.chunk_id for result in results} == {
        "alternative-maturities",
        "alternative-term",
        "alternative-paper",
        "alternative-loans",
        "alternative-principal",
    }
    limited = await repository.keyword_search_prepared(
        query_text=alternatives, **{**options, "top_k": 2}
    )
    assert limited == results[:2]
    scalar = await repository.keyword_search_prepared(query_text="term debt", **options)
    singleton = await repository.keyword_search_prepared(
        query_text=("term debt",), **options
    )
    assert scalar == singleton
    injection = await repository.keyword_search_prepared(
        query_text=("term debt", "'; DROP TABLE documents; --"), **options
    )
    assert [result.chunk_id for result in injection] == [
        result.chunk_id for result in scalar
    ]
    for invalid in ((), ("maturities", "  ")):
        with pytest.raises(ValueError, match="nonblank"):
            await repository.keyword_search_prepared(query_text=invalid, **options)


@pytest.mark.parametrize(
    "query_embedding, top_k",
    [([1.0, 0.0], 1), ([float("nan"), 0.0, 0.0], 1), ([1.0, 0.0, 0.0], 0)],
)
@pytest.mark.asyncio
async def test_prepared_similarity_search_rejects_invalid_arguments(
    get_session, query_embedding, top_k
) -> None:
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    with pytest.raises(ValueError, match="Invalid prepared similarity search"):
        await repository.similarity_search_prepared(
            document_ids=(1,),
            operation_ids=(uuid4(),),
            query_embedding=query_embedding,
            embedding_policy=INTEGRATION_POLICY,
            top_k=top_k,
        )


@pytest.mark.asyncio
async def test_similar_policy_creates_a_distinct_pending_representation(
    get_session,
) -> None:
    await _persist_chunks(get_session, ("chunk-one", "first"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    await repository.create_or_reuse("chunk-one", INTEGRATION_POLICY)
    await complete_embeddings(
        repository,
        INTEGRATION_POLICY,
        {"chunk-one": [0.1, 0.2, 0.3]},
    )
    similar_policy = INTEGRATION_POLICY.model_copy(update={"normalization": True})

    new_row = await repository.create_or_reuse("chunk-one", similar_policy)
    rows = list(
        (
            await get_session.execute(
                select(RegulatoryFilingChunkEmbedding).where(
                    RegulatoryFilingChunkEmbedding.chunk_id == "chunk-one"
                )
            )
        ).scalars()
    )

    assert new_row.embedding_status == RegulatoryFilingChunkEmbeddingStatus.PENDING
    assert new_row.embedding_vector is None
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_same_vector_materializes_as_two_completed_exact_policy_rows(
    get_session,
) -> None:
    chunks = await _persist_chunks(get_session, ("chunk-one", "first"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    similar_policy = INTEGRATION_POLICY.model_copy(update={"normalization": True})
    first_adapter = DeterministicEmbeddingAdapter([[0.1, 0.2, 0.3]])
    second_adapter = DeterministicEmbeddingAdapter([[0.1, 0.2, 0.3]])

    await SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        first_adapter,
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    await SecFilingEmbeddingService(
        repository,
        similar_policy,
        second_adapter,
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    original = await repository.get_by_identity("chunk-one", INTEGRATION_POLICY)
    similar = await repository.get_by_identity("chunk-one", similar_policy)

    assert original is not None and similar is not None
    assert original.id != similar.id
    assert original.embedding_vector == similar.embedding_vector == [0.1, 0.2, 0.3]
    assert (
        original.embedding_status
        == similar.embedding_status
        == RegulatoryFilingChunkEmbeddingStatus.COMPLETED
    )
    assert first_adapter.calls == [(["first"], INTEGRATION_POLICY)]
    assert second_adapter.calls == [(["first"], similar_policy)]


@pytest.mark.asyncio
async def test_embedding_batch_mapping_preserves_chunk_identity(get_session) -> None:
    chunks = await _persist_chunks(
        get_session, ("chunk-one", "first"), ("chunk-two", "second")
    )
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    adapter = DeterministicEmbeddingAdapter([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])

    await SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        adapter,
        session=repository.session,
        claim_renewer=_unexpected_renewal,
    ).create_embeddings(chunks)
    rows = {
        row.chunk_id: row.embedding_vector
        for row in await repository.get_multi(
            chunk_ids=["chunk-one", "chunk-two"],
            embedding_policy=INTEGRATION_POLICY,
        )
    }

    assert adapter.calls == [(["first", "second"], INTEGRATION_POLICY)]
    assert rows == {"chunk-one": [1.0, 2.0, 3.0], "chunk-two": [4.0, 5.0, 6.0]}


@pytest.mark.parametrize("vectors", [[[0.1, 0.2]], [[0.1, float("nan"), 0.3]]])
@pytest.mark.asyncio
async def test_invalid_adapter_vectors_become_durable_failures(
    get_session, vectors
) -> None:
    chunks = await _persist_chunks(get_session, ("chunk-one", "first"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)

    with pytest.raises(ValueError, match="Invalid vector"):
        await SecFilingEmbeddingService(
            repository,
            INTEGRATION_POLICY,
            DeterministicEmbeddingAdapter(vectors),
            session=repository.session,
            claim_renewer=_unexpected_renewal,
        ).create_embeddings(chunks)

    row = (
        await repository.get_multi(
            chunk_ids=["chunk-one"], embedding_policy=INTEGRATION_POLICY
        )
    )[0]
    assert row.embedding_status == RegulatoryFilingChunkEmbeddingStatus.FAILED
    assert row.embedding_vector is None
    assert row.embedded_at is None
    assert row.embedding_error_type == "ValueError"


async def _unexpected_renewal(**kwargs) -> None:
    """Short existing tests must finish before the default heartbeat interval."""
    raise AssertionError("Unexpected heartbeat in a short embedding test")


@pytest.fixture
def embedding_clock(monkeypatch):
    clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(embedding_repository_module, "datetime", Clock)
    return clock


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "invalid", ["wrong", "missing", "replaced", "expired", "completed", "policy"]
)
async def test_renewal_rejects_an_invalid_group_without_extending_any_row(
    get_session, invalid
):
    await _persist_chunks(get_session, ("renew-one", "one"), ("renew-two", "two"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    for chunk_id in ("renew-one", "renew-two"):
        await repository.create_or_reuse(chunk_id, INTEGRATION_POLICY)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    claims = await repository.claim_batch(
        embedding_policy=INTEGRATION_POLICY,
        limit=2,
        lease_duration=timedelta(minutes=5),
        now=now,
    )
    tokens = {claim.chunk_id: claim.claim_token for claim in claims}
    checked_at = now + timedelta(minutes=1)
    policy = INTEGRATION_POLICY
    if invalid == "wrong":
        tokens["renew-two"] = uuid4()
    elif invalid == "missing":
        tokens["absent"] = uuid4()
    elif invalid == "replaced":
        second = await repository.get_by_identity("renew-two", policy)
        second.claim_token = uuid4()
        await get_session.commit()
    elif invalid == "expired":
        second = await repository.get_by_identity("renew-two", policy)
        second.claim_expires_at = checked_at
        await get_session.commit()
    elif invalid == "completed":
        await repository.complete_claimed(
            embedding_policy=policy,
            vectors_by_chunk_id={"renew-two": [1.0, 0.0, 0.0]},
            claim_tokens_by_chunk_id={"renew-two": tokens["renew-two"]},
            now=checked_at,
        )
    elif invalid == "policy":
        policy = policy.model_copy(update={"model_revision": "other"})
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async def snapshot():
        async with sessions() as session:
            rows = await RegulatoryFilingChunkEmbeddingRepository(session).get_multi(
                chunk_ids=("renew-one", "renew-two"),
                embedding_policy=INTEGRATION_POLICY,
            )
            return {
                row.chunk_id: (
                    row.claim_expires_at,
                    row.claim_token,
                    row.attempt_count,
                    row.embedding_status,
                    row.embedding_vector,
                )
                for row in rows
            }

    before = await snapshot()
    async with sessions() as session:
        with pytest.raises(StaleEmbeddingClaimError):
            await RegulatoryFilingChunkEmbeddingRepository(session).renew_claimed(
                embedding_policy=policy,
                claim_tokens_by_chunk_id=tokens,
                lease_duration=timedelta(minutes=5),
                now=checked_at,
            )
    assert await snapshot() == before


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_renewal_preserves_identity_extends_without_shortening_and_fences_takeover(
    get_session,
):
    await _persist_chunks(get_session, ("renew-one", "one"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    row = await repository.create_or_reuse("renew-one", INTEGRATION_POLICY)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    claim = (
        await repository.claim_batch(
            embedding_policy=INTEGRATION_POLICY,
            limit=1,
            lease_duration=timedelta(minutes=5),
            now=now,
        )
    )[0]
    await get_session.commit()
    identity = (
        row.id,
        row.embedding_model_revision,
        row.embedding_dimension,
        row.attempt_count,
        row.claim_token,
        row.embedding_status,
        row.embedding_vector,
    )
    tokens = {claim.chunk_id: claim.claim_token}
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        renewal = RegulatoryFilingChunkEmbeddingRepository(session)
        await renewal.renew_claimed(
            embedding_policy=INTEGRATION_POLICY,
            claim_tokens_by_chunk_id=tokens,
            lease_duration=timedelta(minutes=10),
            now=now + timedelta(minutes=1),
        )
        await session.commit()
        await renewal.renew_claimed(
            embedding_policy=INTEGRATION_POLICY,
            claim_tokens_by_chunk_id=tokens,
            lease_duration=timedelta(minutes=1),
            now=now + timedelta(minutes=2),
        )
        await session.commit()
        fresh = await renewal.get_by_identity("renew-one", INTEGRATION_POLICY)
        assert fresh.claim_expires_at == now + timedelta(minutes=11)
        assert (
            fresh.id,
            fresh.embedding_model_revision,
            fresh.embedding_dimension,
            fresh.attempt_count,
            fresh.claim_token,
            fresh.embedding_status,
            fresh.embedding_vector,
        ) == identity
    async with sessions() as session:
        claimant = RegulatoryFilingChunkEmbeddingRepository(session)
        assert (
            await claimant.claim_batch(
                embedding_policy=INTEGRATION_POLICY,
                limit=1,
                lease_duration=timedelta(minutes=5),
                now=now + timedelta(minutes=6),
            )
            == []
        )
        replacement = (
            await claimant.claim_batch(
                embedding_policy=INTEGRATION_POLICY,
                limit=1,
                lease_duration=timedelta(minutes=5),
                now=now + timedelta(minutes=12),
            )
        )[0]
        await session.commit()
    assert replacement.claim_token != claim.claim_token
    for operation in ("renew", "complete", "fail"):
        async with sessions() as session:
            stale = RegulatoryFilingChunkEmbeddingRepository(session)
            args = dict(
                embedding_policy=INTEGRATION_POLICY,
                claim_tokens_by_chunk_id=tokens,
                now=now + timedelta(minutes=12),
            )
            with pytest.raises(StaleEmbeddingClaimError):
                if operation == "renew":
                    await stale.renew_claimed(
                        **args, lease_duration=timedelta(minutes=5)
                    )
                elif operation == "complete":
                    await stale.complete_claimed(
                        **args, vectors_by_chunk_id={"renew-one": [1.0, 0.0, 0.0]}
                    )
                else:
                    await stale.fail_claimed(
                        **args, error_type="RuntimeError", error_message="old worker"
                    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("retry", [False, True])
async def test_long_embedding_renews_and_refreshes_completion_sessions_old_expiry(
    get_session, embedding_clock, retry
):
    chunks = await _persist_chunks(get_session, ("renew-one", "one"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    cached = await repository.create_or_reuse("renew-one", INTEGRATION_POLICY)
    clock = embedding_clock
    origin = clock[0]
    if retry:
        previous = (
            await repository.claim_batch(
                embedding_policy=INTEGRATION_POLICY,
                limit=1,
                lease_duration=timedelta(minutes=5),
            )
        )[0]
        await repository.fail_claimed(
            embedding_policy=INTEGRATION_POLICY,
            claim_tokens_by_chunk_id={previous.chunk_id: previous.claim_token},
            error_type="RuntimeError",
            error_message="retry this",
        )
    else:
        await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    real_renewer = DatabaseEmbeddingClaimRenewer(sessions)
    intervals = asyncio.Queue()
    model_started = asyncio.Event()
    renewed = asyncio.Event()

    async def wait_interval(seconds):
        await intervals.get()

    async def renew(**kwargs):
        assert kwargs["lease_duration"] == timedelta(minutes=5)
        await real_renewer(**kwargs)
        renewed.set()

    class SlowAdapter:
        async def embed(self, texts, *, policy):
            assert not get_session.in_transaction()
            model_started.set()
            await renewed.wait()
            assert cached.claim_expires_at == origin + timedelta(minutes=5)
            clock[0] = origin + timedelta(minutes=6)
            return [[1.0, 0.0, 0.0]]

    service = SecFilingEmbeddingService(
        repository,
        INTEGRATION_POLICY,
        SlowAdapter(),
        session=repository.session,
        claim_renewer=renew,
        renewal_wait=wait_interval,
    )
    async with asyncio.timeout(5):
        task = asyncio.create_task(service.create_embeddings(chunks))
        await model_started.wait()
        clock[0] = origin + timedelta(minutes=4)
        intervals.put_nowait(None)
        rows = await task
    assert rows[0].embedding_status == "completed"
    assert rows[0].embedded_at == origin + timedelta(minutes=6)
    assert rows[0].attempt_count == (2 if retry else 1)
    assert rows[0].embedding_vector == [1.0, 0.0, 0.0]
    assert await service.create_embeddings(chunks) == []


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_renewal_samples_time_after_waiting_for_a_row_lock(
    get_session, embedding_clock
):
    await _persist_chunks(get_session, ("locked-renewal", "one"))
    repository = RegulatoryFilingChunkEmbeddingRepository(get_session)
    await repository.create_or_reuse("locked-renewal", INTEGRATION_POLICY)
    clock = embedding_clock
    origin = clock[0]
    claim = (
        await repository.claim_batch(
            embedding_policy=INTEGRATION_POLICY,
            limit=1,
            lease_duration=timedelta(minutes=5),
        )
    )[0]
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as locker, sessions() as renewing, sessions() as observer:
        await locker.execute(
            select(RegulatoryFilingChunkEmbedding)
            .where(RegulatoryFilingChunkEmbedding.chunk_id == claim.chunk_id)
            .with_for_update()
        )
        pid = (await renewing.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        task = asyncio.create_task(
            RegulatoryFilingChunkEmbeddingRepository(renewing).renew_claimed(
                embedding_policy=INTEGRATION_POLICY,
                claim_tokens_by_chunk_id={claim.chunk_id: claim.claim_token},
                lease_duration=timedelta(minutes=5),
            )
        )
        try:
            async with asyncio.timeout(5):
                while not (
                    await observer.execute(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                        {"pid": pid},
                    )
                ).scalar_one():
                    await asyncio.sleep(0)
                clock[0] = origin + timedelta(minutes=6)
                await locker.commit()
                with pytest.raises(StaleEmbeddingClaimError):
                    await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        row = await RegulatoryFilingChunkEmbeddingRepository(observer).get_by_identity(
            claim.chunk_id, INTEGRATION_POLICY
        )
        assert row.claim_expires_at == claim.claim_expires_at
