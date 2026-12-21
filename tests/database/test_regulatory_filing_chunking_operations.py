"""Integration tests for durable whole-document SEC chunking operations."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, null, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from claim_helpers import complete_embeddings

from app.domain.sec_filings import CreateSecFilingDocument
from app.services.documents.sec_edgar.chunker import (
    ChunkingOperationFailedError,
    FilingDocumentChecksumMismatchError,
    RegulatoryFilingChunkingService,
)
from app.services.documents.sec_edgar.chunker import (
    ChunkingContext,
    SecDocumentChunker,
)
from app.services.documents.sec_edgar.filing_parsers import (
    SecFilingHtmlParser,
)
from app.services.documents.sec_edgar.chunk_citation_spans import (
    with_citation_spans,
)
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    ChunkingPolicy,
    ChunkingStrategy,
    EmbeddingPolicy,
)
from app.external_apis.adapters.object_storage import ObjectStorage
from storage_fakes import InMemoryObjectStorage
from database.crud.documents.regulatory_filing_chunking_operations import (
    RegulatoryFilingChunkingOperationRepository,
    StaleChunkingClaimError,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.accounts.models import UserTable
from database.research_jobs.models import ResearchJob
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy


async def _rows(session, model):
    """Read every saved row of one model in this test's private schema."""
    return list(await session.scalars(select(model)))


async def _document(
    get_session,
    raw_html: bytes,
    *,
    form_type: str = "10-K",
    accession_number: str = "0000320193-25-000001",
):
    """Persist one joined SEC Filing Document for chunking."""

    key = f"documents/sec_edgar/{accession_number}/aapl-20241228.htm"
    return await SecFilingDocumentRepository(get_session).create_or_get(
        CreateSecFilingDocument(
            cik="0000320193",
            accession_number=accession_number,
            document_name="aapl-20241228.htm",
            form_type=form_type,
            filing_date=date(2025, 2, 1),
            object_key=key,
            object_uri=f"memory://{key}",
            content_sha256=sha256(raw_html).hexdigest(),
            content_length=len(raw_html),
            content_type="text/html",
            source_url="https://www.sec.gov/Archives/example.htm",
            downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
            submission_metadata={"primaryDocument": "aapl-20241228.htm"},
        )
    )


def _service(get_session, storage: ObjectStorage) -> RegulatoryFilingChunkingService:
    """Build the direct whole-document chunking service."""

    return RegulatoryFilingChunkingService(
        storage,
        RegulatoryFilingChunkingOperationRepository(get_session),
        session=get_session,
    )


@pytest.mark.asyncio
async def test_identical_rerun_reuses_one_completed_operation_and_chunk_set(
    get_session,
) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>One durable business section.</p>"
    document = await _document(get_session, raw_html)
    service = _service(
        get_session, InMemoryObjectStorage({document.object_key: raw_html})
    )

    first = await service.chunk(document.id, chunking_policy=CHUNKING_POLICY)
    repeated = await service.chunk(document.id, chunking_policy=CHUNKING_POLICY)

    assert repeated.operation_id == first.operation_id
    assert [item.chunk_payload.chunk_id for item in repeated.chunks] == [
        item.chunk_payload.chunk_id for item in first.chunks
    ]
    assert len(await _rows(get_session, RegulatoryFilingChunks)) == 1
    operations = await _rows(get_session, RegulatoryFilingChunkingOperation)
    assert len(operations) == 1
    assert operations[0].attempt_count == 1
    assert operations[0].status is RegulatoryFilingChunkingOperationStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("legacy_attempt", "expected_parser"),
    [("recorded", "linked-quarterly/v26"), ("missing", None), ("retried", None)],
)
async def test_run_records_original_parser_when_reusing_chunks_under_another_policy_label(
    get_session, legacy_attempt, expected_parser
):
    raw = b"<h1>Item 1. Business</h1><p>Existing evidence.</p>"
    document = await _document(get_session, raw)
    owner = UserTable(
        username="parser-owner", email="parser@example.com", hashed_password="test"
    )
    get_session.add(owner)
    await get_session.flush()
    job = ResearchJob(user_id=owner.id, ticker="BE")
    get_session.add(job)
    await get_session.flush()
    policy = CHUNKING_POLICY
    jobs = SecFilingProcessingJobRepository(get_session)
    processing, _ = await jobs.ensure_for_research_job(
        job.id,
        filing_selection_policy={},
        chunking_policy=policy.model_dump(mode="json"),
        embedding_policy={},
    )
    get_session.add(
        SecFilingProcessingJobDocument(
            processing_job_id=processing.id,
            filing_document_id=document.id,
            cik=document.cik,
            accession_number=document.accession_number,
            document_name=document.document_name,
        )
    )
    await get_session.commit()
    produced = await _service(
        get_session, InMemoryObjectStorage({document.object_key: raw})
    ).chunk(document.id, chunking_policy=policy)

    [operation] = await _rows(get_session, RegulatoryFilingChunkingOperation)
    # An unprojectable chunk's spans are saved as JSON null.
    await get_session.execute(
        update(RegulatoryFilingChunks).values(citation_spans=None)
    )
    # Model rows already completed before the publication guard was installed.
    operation.parser_version = "linked-quarterly/v26"
    if legacy_attempt == "missing":
        operation.parser_version = operation.parser_attempt = None
    elif legacy_attempt == "retried":
        # An uninstrumented worker increments the attempt and leaves the old stamp.
        operation.attempt_count += 1
    await get_session.commit()
    service = RegulatoryFilingChunkingService(
        InMemoryObjectStorage({document.object_key: raw}),
        RegulatoryFilingChunkingOperationRepository(
            get_session, processing_job_id=processing.id
        ),
        session=get_session,
    )
    result = await service.chunk(document.id, chunking_policy=policy)
    assert result.reused
    assert operation.verified_parser_version == CURRENT_SEC_PARSER_RELEASE.parser_id
    # The matching replay's spans fill the reused chunks.
    assert result.chunks == produced.chunks
    # Once verified, even a reader with no source object can reuse the chunks.
    repeated = await _service(get_session, InMemoryObjectStorage({})).chunk(
        document.id, chunking_policy=policy
    )
    assert repeated.reused and repeated.operation_id == operation.id
    assert repeated.chunks == produced.chunks
    recorded = select(SecFilingProcessingJobDocument.parser_version)
    assert await get_session.scalar(recorded) == expected_parser


@pytest.mark.asyncio
@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("old_count", [0, 1, 2])
async def test_historical_gaps_rebuild_once_and_preserve_each_jobs_retrieval(
    get_session, old_count
):
    raw = (
        b"<h1>Item 1. Business</h1><p>Copper products.</p>"
        b"<h1>Item 1A. Risk Factors</h1><p>Copper prices.</p>"
    )
    document = await _document(get_session, raw)
    storage = InMemoryObjectStorage({document.object_key: raw})
    policy = CHUNKING_POLICY
    embedding = EmbeddingPolicy(
        policy_id="retrieval",
        version="v1",
        model="fixture-model",
        model_revision="fixture",
        embedding_dimension=3,
        normalization=True,
    )
    original = await _service(get_session, storage).chunk(
        document.id, chunking_policy=policy
    )
    assert original.chunk_count == 2
    original_ids = [c.chunk_payload.chunk_id for c in original.chunks]
    repo = RegulatoryFilingChunkingOperationRepository(get_session)
    [historical] = await _rows(get_session, RegulatoryFilingChunkingOperation)
    # Recreate a completed but unverified historical result in this test's private schema.
    await get_session.execute(
        delete(RegulatoryFilingChunks).where(
            RegulatoryFilingChunks.chunk_id.in_(original_ids[old_count:])
        )
    )
    if old_count == 2:
        # A complete count can still hide a stale citation offset.
        await get_session.execute(
            update(RegulatoryFilingChunks)
            .where(RegulatoryFilingChunks.chunk_id == original_ids[0])
            .values(end_offset=RegulatoryFilingChunks.end_offset + 1)
        )
    historical.chunk_count = old_count
    historical.parser_version = historical.parser_attempt = None
    jobs = [
        SecFilingProcessingJob(
            ticker="BE",
            filing_selection_policy={},
            chunking_policy=policy.model_dump(mode="json"),
            embedding_policy=embedding.model_dump(mode="json"),
        )
        for _ in range(3)
    ]
    get_session.add_all(jobs)
    await get_session.flush()
    for job in jobs:
        get_session.add(
            SecFilingProcessingJobDocument(
                processing_job_id=job.id,
                filing_document_id=document.id,
                cik=document.cik,
                accession_number=document.accession_number,
                document_name=document.document_name,
            )
        )
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async def prepare(job_id, source):
        async with sessions() as session:
            service = RegulatoryFilingChunkingService(
                source,
                RegulatoryFilingChunkingOperationRepository(
                    session, processing_job_id=job_id
                ),
                session=session,
            )
            return await service.ensure_chunked(document.id, chunking_policy=policy)

    with pytest.raises(FilingDocumentChecksumMismatchError):
        await prepare(
            jobs[1].id, InMemoryObjectStorage({document.object_key: b"corrupt"})
        )
    assert len(await _rows(get_session, RegulatoryFilingChunkingOperation)) == 1
    first, second = await asyncio.gather(
        *(prepare(job.id, storage) for job in jobs[1:])
    )
    assert first.operation_id == second.operation_id != original.operation_id
    assert sorted([first.reused, second.reused]) == [False, True]
    assert len(await _rows(get_session, RegulatoryFilingChunkingOperation)) == 2
    assert first.chunk_count == second.chunk_count == 2
    new_ids = {chunk.chunk_payload.chunk_id for chunk in first.chunks}
    assert new_ids.isdisjoint(original_ids)
    assert new_ids == {
        f"secchunk_{sha256(f'{chunk_id}:generation:1'.encode()).hexdigest()}"
        for chunk_id in original_ids
    }
    assert [
        chunk.chunk_payload.chunk_id
        for chunk in await repo.get_chunk_requests(original.operation_id)
    ] == original_ids[:old_count]
    fast = await prepare(jobs[1].id, InMemoryObjectStorage({}))
    assert fast.reused and fast.operation_id == first.operation_id

    embeddings = RegulatoryFilingChunkEmbeddingRepository(get_session)
    for chunk_id in [*original_ids[:old_count], *new_ids]:
        await embeddings.create_or_reuse(chunk_id, embedding)
        await complete_embeddings(embeddings, embedding, {chunk_id: [1.0, 0.0, 0.0]})
    for job, expected_ids in zip(
        jobs, [set(original_ids[:old_count]), new_ids, new_ids], strict=True
    ):
        args = dict(
            processing_job_id=job.id,
            chunking_policy=policy,
            embedding_policy=embedding,
            top_k=5,
        )
        keyword = await embeddings.keyword_search_selected(query_text="copper", **args)
        semantic = await embeddings.similarity_search_selected(
            query_embedding=[1.0, 0.0, 0.0], **args
        )
        assert (
            {row.chunk_id for row in keyword}
            == {row.chunk_id for row in semantic}
            == expected_ids
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded_producer", [True, False])
async def test_unreadable_chunk_metadata_is_rebuilt_without_editing_original(
    get_session, recorded_producer
):
    raw = b"<h1>Item 1. Business</h1><p>Cash flow increased.</p>"
    document = await _document(get_session, raw)
    policy = CHUNKING_POLICY
    service = _service(get_session, InMemoryObjectStorage({document.object_key: raw}))
    original = await service.chunk(document.id, chunking_policy=policy)
    [historical] = await _rows(get_session, RegulatoryFilingChunkingOperation)
    if not recorded_producer:
        historical.parser_attempt = historical.parser_version = None
    [old_chunk] = await _rows(get_session, RegulatoryFilingChunks)
    stored_id = old_chunk.chunk_id
    old_chunk.chunk_metadata = {"legacy": "missing checksums and provenance"}
    await get_session.commit()

    rebuilt = await service.chunk(document.id, chunking_policy=policy)

    assert not rebuilt.reused and rebuilt.operation_id != original.operation_id
    [replacement] = rebuilt.chunks
    assert replacement.chunk_payload.chunk_id != stored_id
    assert replacement.chunk_metadata == original.chunks[0].chunk_metadata
    assert (
        replacement.chunk_payload.chunk_content
        == original.chunks[0].chunk_payload.chunk_content
    )
    await get_session.refresh(old_chunk)
    assert old_chunk.chunk_id == stored_id
    assert old_chunk.chunk_metadata == {"legacy": "missing checksums and provenance"}
    reused = await _service(get_session, InMemoryObjectStorage({})).chunk(
        document.id, chunking_policy=policy
    )
    assert reused.reused and reused.operation_id == rebuilt.operation_id


@pytest.mark.asyncio
async def test_complete_policy_identity_creates_a_distinct_operation(
    get_session,
) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>Policy-specific chunks.</p>"
    document = await _document(get_session, raw_html)
    service = _service(
        get_session, InMemoryObjectStorage({document.object_key: raw_html})
    )
    next_policy = ChunkingPolicy(
        policy_id="private_document",
        version="v2",
        strategy=ChunkingStrategy.DOCUMENT,
        tokenizer="cl100k_base",
        max_tokens=400,
        overlap_tokens=40,
    )

    first = await service.chunk(document.id, chunking_policy=CHUNKING_POLICY)
    second = await service.chunk(document.id, chunking_policy=next_policy)

    assert first.operation_id != second.operation_id
    assert len(await _rows(get_session, RegulatoryFilingChunkingOperation)) == 2


@pytest.mark.asyncio
async def test_quarterly_filing_persists_embedded_disclosures_in_one_parent_section(
    get_session,
) -> None:
    fixture = Path(__file__).parents[1] / "fixtures/sec_edgar/0001664703-19-000014"
    raw = (fixture / "part-ii-disclosures.htm").read_bytes()
    document = await _document(get_session, raw, form_type="10-Q")
    service = _service(get_session, InMemoryObjectStorage({document.object_key: raw}))
    policy = CHUNKING_POLICY

    first = await service.chunk(document.id, chunking_policy=policy)
    # Chunks saved before citation spans existed hold SQL NULL.
    await get_session.execute(
        update(RegulatoryFilingChunks).values(citation_spans=null())
    )
    await get_session.commit()
    repeated = await service.chunk(document.id, chunking_policy=policy)
    unparsed = await _service(get_session, InMemoryObjectStorage({})).chunk(
        document.id, chunking_policy=policy
    )

    parsed = SecFilingHtmlParser().parse(raw.decode(), form_type="10-Q")
    replay = SecDocumentChunker().chunk(
        parsed,
        context=ChunkingContext(
            document.id, document.content_sha256, document.filing_date
        ),
        policy=policy,
    )

    assert [section.path for section in parsed.sections] == [
        "part_ii_item_5",
        "part_ii_item_6",
    ]
    assert repeated.reused
    assert first.chunks == repeated.chunks == unparsed.chunks
    assert repeated.chunks == tuple(
        with_citation_spans(
            parsed, document_sha256=document.content_sha256, chunks=replay
        )
    )
    assert all(chunk.citation_spans for chunk in repeated.chunks)
    persisted = repeated.chunks
    disclosure = "\n".join(
        chunk.chunk_payload.chunk_content
        for chunk in persisted
        if chunk.chunk_metadata.section_path == "part_ii_item_5"
    )
    for expected in ("Item 5.02", "Kelly Ayotte", "Item 5.07", "Annual Meeting"):
        assert expected in disclosure
    assert any(
        chunk.chunk_metadata.section_path == "part_ii_item_6"
        and "exhibits" in chunk.chunk_payload.chunk_content.lower()
        for chunk in persisted
    )
    by_path = {section.path: section.text for section in parsed.sections}
    for chunk in persisted:
        metadata = chunk.chunk_metadata
        assert (
            by_path[metadata.section_path][metadata.start_offset : metadata.end_offset]
            == chunk.chunk_payload.chunk_content
        )


@pytest.mark.asyncio
async def test_source_corruption_records_failed_operation_without_chunks(
    get_session,
) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>Verified source.</p>"
    document = await _document(get_session, raw_html)
    service = _service(
        get_session,
        InMemoryObjectStorage({document.object_key: raw_html + b"corrupt"}),
    )

    with pytest.raises(FilingDocumentChecksumMismatchError):
        await service.chunk(document.id, chunking_policy=CHUNKING_POLICY)

    operation = (await _rows(get_session, RegulatoryFilingChunkingOperation))[0]
    assert operation.status is RegulatoryFilingChunkingOperationStatus.FAILED
    assert operation.retryable is False
    assert operation.error_type == "FilingDocumentChecksumMismatchError"
    assert len(operation.error_message or "") <= 2000
    assert await _rows(get_session, RegulatoryFilingChunks) == []


@pytest.mark.parametrize(
    ("parser", "attempt", "count", "reason"),
    [
        (None, None, 1, "SEC parser"),
        ("linked-quarterly/v26", 1, 1, "SEC parser"),
        (CURRENT_SEC_PARSER_RELEASE.parser_id, 0, 1, "SEC parser"),
        (CURRENT_SEC_PARSER_RELEASE.parser_id, 1, 0, "nonempty chunk set"),
        (CURRENT_SEC_PARSER_RELEASE.parser_id, 1, 5, "nonempty chunk set"),
    ],
)
async def test_database_fences_stale_workers_even_when_they_skip_application_checks(
    get_session, parser, attempt, count, reason
):
    document = await _document(get_session, b"<p>Test source.</p>")
    repository = RegulatoryFilingChunkingOperationRepository(get_session)
    claim = await repository.claim(
        document.id, CHUNKING_POLICY, lease_duration=timedelta(minutes=5)
    )
    with pytest.raises(IntegrityError, match=reason):
        async with get_session.begin_nested():
            await get_session.execute(
                text(
                    "UPDATE regulatory_filing_chunking_operations SET status='completed', "
                    "claim_token=NULL, claim_expires_at=NULL, finished_at=now(), "
                    "parser_version=:parser, parser_attempt=:attempt, chunk_count=:count "
                    "WHERE id=:id"
                ),
                {
                    "parser": parser,
                    "attempt": attempt,
                    "count": count,
                    "id": claim.operation_id,
                },
            )
    [operation] = await _rows(get_session, RegulatoryFilingChunkingOperation)
    assert operation.status is RegulatoryFilingChunkingOperationStatus.RUNNING


@pytest.mark.asyncio
async def test_claim_is_exclusive_until_expiry_then_fences_stale_worker(
    get_session,
) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>Lease behavior.</p>"
    document = await _document(get_session, raw_html)
    repository = RegulatoryFilingChunkingOperationRepository(get_session)
    claimed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    first = await repository.claim(
        document.id,
        CHUNKING_POLICY,
        lease_duration=timedelta(minutes=5),
        now=claimed_at,
    )
    competing = await repository.claim(
        document.id,
        CHUNKING_POLICY,
        lease_duration=timedelta(minutes=5),
        now=claimed_at + timedelta(minutes=1),
    )
    takeover = await repository.claim(
        document.id,
        CHUNKING_POLICY,
        lease_duration=timedelta(minutes=5),
        now=claimed_at + timedelta(minutes=6),
    )

    assert first.claim_token is not None
    assert competing.claim_token is None
    assert takeover.claim_token not in {None, first.claim_token}
    assert takeover.attempt_count == 2
    with pytest.raises(StaleChunkingClaimError):
        await repository.complete(
            operation_id=first.operation_id,
            claim_token=first.claim_token,
            chunks=[],
            now=claimed_at + timedelta(minutes=6),
        )


@pytest.mark.asyncio
async def test_failure_details_are_bounded_redacted_without_nul_and_require_current_claim(
    get_session,
) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>Failure behavior.</p>"
    document = await _document(get_session, raw_html)
    repository = RegulatoryFilingChunkingOperationRepository(get_session)
    claimed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    claim = await repository.claim(
        document.id,
        CHUNKING_POLICY,
        lease_duration=timedelta(minutes=5),
        now=claimed_at,
    )

    with pytest.raises(StaleChunkingClaimError):
        await repository.fail(
            operation_id=claim.operation_id,
            claim_token=uuid4(),
            error_type="ParserError" * 100,
            error_message="broken" * 1000,
            retryable=True,
            now=claimed_at + timedelta(minutes=1),
        )

    url = "GET https://provider.example/filing?apikey="
    failed = await repository.fail(
        operation_id=claim.operation_id,
        claim_token=claim.claim_token,
        error_type="ParserError" * 100,
        error_message=f"{url}SECRET " + "\x00broken" * 1000,
        retryable=True,
        now=claimed_at + timedelta(minutes=1),
    )
    assert failed.status is RegulatoryFilingChunkingOperationStatus.FAILED
    assert len(failed.error_type or "") <= 128
    assert failed.error_message == (f"{url}[REDACTED] " + "broken" * 1000)[:2000]


@pytest.mark.asyncio
async def test_persistence_failure_rolls_back_complete_chunk_set(get_session) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>Atomic chunk persistence.</p>"
    document = await _document(get_session, raw_html)
    repository = RegulatoryFilingChunkingOperationRepository(get_session)
    claim = await repository.claim(
        document.id,
        CHUNKING_POLICY,
        lease_duration=timedelta(minutes=5),
    )
    parsed = SecFilingHtmlParser().parse(raw_html.decode(), form_type="10-K")
    chunks = SecDocumentChunker().chunk(
        parsed,
        context=ChunkingContext(
            document_id=document.id,
            document_sha256=document.content_sha256,
            filing_report_date=document.filing_date,
        ),
        policy=CHUNKING_POLICY,
    )

    duplicate_position = chunks[0].model_copy(
        update={
            "chunk_payload": chunks[0].chunk_payload.model_copy(
                update={"chunk_id": "secchunk_duplicate_position"}
            )
        }
    )

    with pytest.raises(IntegrityError):
        await repository.complete(
            operation_id=claim.operation_id,
            claim_token=claim.claim_token,
            chunks=[chunks[0], duplicate_position],
        )

    assert await _rows(get_session, RegulatoryFilingChunks) == []
    operation = await repository.get(claim.operation_id)
    assert operation is not None
    assert operation.status is RegulatoryFilingChunkingOperationStatus.RUNNING


@pytest.mark.asyncio
async def test_retrieval_resolves_citations_directly_through_operation(
    get_session,
) -> None:
    raw_html = b"<h1>Item 1. Business</h1><p>Direct citation provenance.</p>"
    document = await _document(get_session, raw_html)
    result = await _service(
        get_session, InMemoryObjectStorage({document.object_key: raw_html})
    ).chunk(document.id, chunking_policy=CHUNKING_POLICY)
    embedding_policy = EmbeddingPolicy(
        policy_id="retrieval",
        version="v1",
        model="fixture-model",
        model_revision="fixture-revision",
        embedding_dimension=3,
        normalization=True,
    )
    embeddings = RegulatoryFilingChunkEmbeddingRepository(get_session)
    chunk_id = result.chunks[0].chunk_payload.chunk_id
    await embeddings.create_or_reuse(chunk_id, embedding_policy)
    await complete_embeddings(
        embeddings,
        embedding_policy,
        {chunk_id: [1.0, 0.0, 0.0]},
    )

    retrieved = await embeddings.similarity_search_prepared(
        document_ids=(document.id,),
        operation_ids=(result.operation_id,),
        query_embedding=[1.0, 0.0, 0.0],
        embedding_policy=embedding_policy,
        top_k=1,
    )

    assert len(retrieved) == 1
    assert retrieved[0].operation_id == result.operation_id
    assert retrieved[0].document_id == document.id
    assert retrieved[0].source_url == document.source_url
    assert retrieved[0].cik == document.cik
    assert retrieved[0].accession_number == document.accession_number
    assert retrieved[0].document_sha256 == document.content_sha256
    assert retrieved[0].chunking_policy_id == CHUNKING_POLICY.policy_id
    assert retrieved[0].chunking_policy_version == CHUNKING_POLICY.version


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("form", "body", "reason"),
    [
        (
            "10-Q",
            b"<p>Consolidated unaudited financial statements for this quarter.</p>",
            "no sections yielded chunks in the quarterly filing",
        ),
        (
            "10-Q",
            b"<h2>Part II</h2><h3>Item 5. Other Information</h3><p>Director resigned.</p>"
            b"<h3>Item 5. Other Information</h3><p>Annual meeting votes.</p>",
            "duplicate chunk position .'part_ii_item_5', 0.",
        ),
        (
            "8-K",
            b"<p>Event reported without an Item heading.</p>",
            "no sections",
        ),
        (
            "10-K",
            b"<p>Financial statements without an Item heading.</p>",
            "no sections",
        ),
    ],
)
async def test_unusable_parse_records_reason_without_partial_chunks_or_retry(
    get_session, form, body, reason
):
    document = await _document(get_session, body, form_type=form)
    service = _service(get_session, InMemoryObjectStorage({document.object_key: body}))

    policy = CHUNKING_POLICY
    with pytest.raises(ValueError, match=reason):
        await service.chunk(document.id, chunking_policy=policy)
    with pytest.raises(ChunkingOperationFailedError, match=reason):
        await service.ensure_chunked(document.id, chunking_policy=policy)

    [operation] = await _rows(get_session, RegulatoryFilingChunkingOperation)
    assert operation.parser_version == CURRENT_SEC_PARSER_RELEASE.parser_id
    assert operation.status is RegulatoryFilingChunkingOperationStatus.FAILED
    assert operation.retryable is False
    assert operation.attempt_count == 1
    assert operation.error_type == "FilingParseError"
    assert document.accession_number in operation.error_message
    assert f"sec_document/{policy.version}" in operation.error_message
    assert await _rows(get_session, RegulatoryFilingChunks) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("with_contents", [True, False])
async def test_one_section_quarterly_parse_gets_review_from_contents_only(
    get_session, with_contents
):
    contents = (
        b"<p>Table of Contents</p><table>"
        b"<tr><td>Item 1.</td><td>Statements</td><td>1</td></tr>"
        b"<tr><td>Item 2.</td><td>Management Discussion</td><td>5</td></tr></table>"
        if with_contents
        else b""
    )
    html = (
        contents
        + b"<h2>Part I</h2><h3>Item 1. Financial Statements</h3><p>Cash on hand.</p>"
    )
    document = await _document(get_session, html, form_type="10-Q")
    service = _service(get_session, InMemoryObjectStorage({document.object_key: html}))

    result = await service.chunk(document.id, chunking_policy=CHUNKING_POLICY)
    operation = await RegulatoryFilingChunkingOperationRepository(get_session).get(
        result.operation_id
    )

    assert operation.status is RegulatoryFilingChunkingOperationStatus.COMPLETED
    assert result.chunk_count == 1
    job = SecFilingProcessingJob(
        ticker="AAPL",
        filing_selection_policy={},
        embedding_policy={},
        chunking_policy=CHUNKING_POLICY.model_dump(mode="json"),
    )
    get_session.add(job)
    await get_session.flush()
    get_session.add(
        SecFilingProcessingJobDocument(
            processing_job_id=job.id,
            filing_document_id=document.id,
            cik=document.cik,
            accession_number=document.accession_number,
            document_name=document.document_name,
        )
    )
    await get_session.flush()
    reviews = await SecFilingProcessingJobRepository(get_session).get_parse_reviews(job)
    if with_contents:
        assert reviews == [
            f"{document.accession_number} (sec_document/{CHUNKING_POLICY.version}): "
            "contents lists 2 distinct "
            "Item numbers; only one section recovered (part_i_item_1)"
        ]
    else:
        assert reviews == []
