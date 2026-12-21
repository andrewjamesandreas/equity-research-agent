"""Tests for SEC Filing Document ingestion."""

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingMetadata,
    RetrievedDocument,
)
from app.domain.sec_filings import FilingDocumentConflictError
from app.services.documents.sec_edgar.ingestion import SecFilingIngestionService
from database.crud.documents.sec_filing_documents import (
    SecFilingDocumentRepository,
)
from database.documents.models import SecFilingDocument
from app.external_apis.adapters.object_storage import ObjectStorage, PutIfAbsentResult


class InMemoryObjectStorage(ObjectStorage):
    """Object storage fake that preserves immutable objects for lineage tests."""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    async def write(self, key: str, content: bytes) -> str:
        self._objects[key] = content
        return f"memory://{key}"

    async def write_if_absent(self, key: str, content: bytes) -> PutIfAbsentResult:
        if key in self._objects:
            return PutIfAbsentResult(uri=f"memory://{key}", created=False)
        self._objects[key] = content
        return PutIfAbsentResult(uri=f"memory://{key}", created=True)

    async def read(self, key: str) -> bytes:
        return self._objects[key]


def _document() -> RetrievedDocument:
    content = b"<html>annual report</html>"
    return RetrievedDocument(
        identity=FilingDocumentIdentity(
            cik="0000320193",
            accession_number="0000320193-25-000001",
            document_name="aapl-20241228.htm",
        ),
        filing_metadata=FilingMetadata(
            form_type="10-K",
            filing_date="2025-02-01",
            submission_metadata={"primary_document": "aapl-20241228.htm"},
        ),
        content=content,
        content_length=26,
        content_type="text/html",
        downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
        sha256=sha256(content).hexdigest(),
        source_url="https://www.sec.gov/example.htm",
    )


def _next_document(document: RetrievedDocument) -> RetrievedDocument:
    """Return a second Filing Document with a distinct canonical identity."""

    identity = replace(
        document.identity,
        accession_number="0000320193-25-000002",
        document_name="aapl-20250329.htm",
    )
    content = b"<html>quarterly report</html>"
    return replace(
        document,
        identity=identity,
        content=content,
        content_length=len(content),
        sha256=sha256(content).hexdigest(),
        source_url="https://www.sec.gov/next-example.htm",
    )


@pytest.mark.asyncio
async def test_ingestion_returns_durable_documents_in_input_order_with_canonical_keys() -> (
    None
):
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    service = SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=AsyncMock(spec=AsyncSession),
    )
    document_repository.get_by_identity.return_value = None
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri=(
            "s3://investment-agent/documents/sec_edgar/cik=0000320193/form=10-K/"
            "filing_date=2025-02-01/accession=0000320193-25-000001/"
            "aapl-20241228.htm"
        ),
        created=True,
    )
    storage_provider.read.return_value = document.content
    document_repository.create_or_get.return_value = SimpleNamespace(
        id=17,
        cik=document.identity.cik,
        accession_number=document.identity.accession_number,
        document_name=document.identity.document_name,
        form_type=document.filing_metadata.form_type,
        filing_date=document.filing_metadata.filing_date,
        object_key=(
            "documents/sec_edgar/cik=0000320193/"
            "accession=0000320193-25-000001/aapl-20241228.htm"
        ),
        object_uri="s3://investment-agent/document",
        content_sha256=document.sha256,
        content_length=document.content_length,
        content_type=document.content_type,
        source_url=document.source_url,
        downloaded_at=document.downloaded_at,
        submission_metadata=document.filing_metadata.submission_metadata,
    )

    persisted = await service.ingest([document])

    storage_provider.write_if_absent.assert_awaited_once_with(
        (
            "documents/sec_edgar/cik=0000320193/"
            "accession=0000320193-25-000001/"
            "aapl-20241228.htm"
        ),
        document.content,
    )
    request = document_repository.create_or_get.await_args.args[0]
    assert request.cik == "0000320193"
    assert request.accession_number == "0000320193-25-000001"
    assert request.document_name == "aapl-20241228.htm"
    assert request.content_sha256 == document.sha256
    assert request.object_uri.startswith("s3://investment-agent/")
    assert request.submission_metadata == {"primary_document": "aapl-20241228.htm"}
    assert persisted[0].id == 17


@pytest.mark.asyncio
async def test_ingestion_reuses_matching_document_without_reuploading() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri="s3://investment-agent/existing-document",
        created=False,
    )
    storage_provider.read.return_value = document.content
    document_repository.get_by_identity.return_value = SimpleNamespace(
        id=17,
        cik=document.identity.cik,
        accession_number=document.identity.accession_number,
        document_name=document.identity.document_name,
        form_type=document.filing_metadata.form_type,
        filing_date=document.filing_metadata.filing_date,
        object_key="documents/sec_edgar/existing-document",
        object_uri="s3://investment-agent/existing-document",
        content_sha256=document.sha256,
        content_length=document.content_length,
        content_type=document.content_type,
        source_url=document.source_url,
        downloaded_at=document.downloaded_at,
        submission_metadata=document.filing_metadata.submission_metadata,
    )
    service = SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=AsyncMock(spec=AsyncSession),
    )

    await service.ingest([document])

    storage_provider.write_if_absent.assert_not_awaited()
    storage_provider.read.assert_awaited_once_with(
        "documents/sec_edgar/existing-document"
    )
    document_repository.create_or_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingestion_reports_identity_and_checksums_for_conflicting_existing_metadata() -> (
    None
):
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    document_repository.get_by_identity.return_value = SimpleNamespace(
        content_sha256="different-checksum",
        content_length=document.content_length,
    )

    with pytest.raises(FilingDocumentConflictError) as error:
        await SecFilingIngestionService(
            storage_provider, document_repository, session=AsyncMock(spec=AsyncSession)
        ).ingest([document])

    assert error.value.identity == (
        "0000320193",
        "0000320193-25-000001",
        "aapl-20241228.htm",
    )
    assert error.value.existing_checksum == "different-checksum"
    assert error.value.incoming_checksum == document.sha256
    storage_provider.write_if_absent.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingestion_rejects_conflicting_existing_content_length() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    document_repository.get_by_identity.return_value = SimpleNamespace(
        content_sha256=document.sha256,
        content_length=document.content_length + 1,
    )

    with pytest.raises(FilingDocumentConflictError, match="content-length conflict"):
        await SecFilingIngestionService(
            storage_provider, document_repository, session=AsyncMock(spec=AsyncSession)
        ).ingest([document])

    storage_provider.write_if_absent.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingestion_reuses_authoritative_metadata() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    stored_document = SimpleNamespace(
        id=17,
        cik=document.identity.cik,
        accession_number=document.identity.accession_number,
        document_name=document.identity.document_name,
        form_type="10-K/A",
        filing_date="2025-02-02",
        object_key="documents/sec_edgar/authoritative-document",
        object_uri="s3://investment-agent/authoritative-document",
        content_sha256=document.sha256,
        content_length=document.content_length,
        content_type=document.content_type,
        source_url="https://www.sec.gov/authoritative-document.htm",
        downloaded_at=document.downloaded_at,
        submission_metadata={"primary_document": "authoritative.htm"},
    )
    document_repository.get_by_identity.return_value = stored_document
    storage_provider.read.return_value = document.content

    persisted = await SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=AsyncMock(spec=AsyncSession),
    ).ingest([document])

    document_repository.create_or_get.assert_not_awaited()
    assert persisted[0].form_type == "10-K/A"
    assert persisted[0].source_url == "https://www.sec.gov/authoritative-document.htm"


@pytest.mark.asyncio
async def test_ingestion_preserves_storage_failures() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    storage_provider.write_if_absent.side_effect = OSError("storage unavailable")
    document_repository.get_by_identity.return_value = None

    with pytest.raises(OSError, match="storage unavailable"):
        await SecFilingIngestionService(
            storage_provider, document_repository, session=AsyncMock(spec=AsyncSession)
        ).ingest([_document()])


@pytest.mark.asyncio
async def test_ingestion_preserves_database_failures() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    document_repository.get_by_identity.return_value = None
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri="s3://investment-agent/new-document", created=True
    )
    document_repository.create_or_get.side_effect = RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        await SecFilingIngestionService(
            storage_provider, document_repository, session=AsyncMock(spec=AsyncSession)
        ).ingest([document])


@pytest.mark.asyncio
async def test_ingestion_recovers_metadata_when_existing_canonical_object_matches() -> (
    None
):
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    document_repository.get_by_identity.return_value = None
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri="s3://investment-agent/existing-document", created=False
    )
    storage_provider.read.return_value = document.content
    document_repository.create_or_get.return_value = SimpleNamespace(
        id=17,
        cik=document.identity.cik,
        accession_number=document.identity.accession_number,
        document_name=document.identity.document_name,
        form_type=document.filing_metadata.form_type,
        filing_date=document.filing_metadata.filing_date,
        object_key=(
            "documents/sec_edgar/cik=0000320193/"
            "accession=0000320193-25-000001/aapl-20241228.htm"
        ),
        object_uri="s3://investment-agent/existing-document",
        content_sha256=document.sha256,
        content_length=document.content_length,
        content_type=document.content_type,
        source_url=document.source_url,
        downloaded_at=document.downloaded_at,
        submission_metadata=document.filing_metadata.submission_metadata,
    )

    persisted = await SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=AsyncMock(spec=AsyncSession),
    ).ingest([document])

    assert persisted[0].id == 17
    document_repository.create_or_get.assert_awaited_once()


@pytest.mark.asyncio
async def test_ingestion_rejects_an_existing_object_with_different_bytes() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri="s3://investment-agent/conflicting-document",
        created=False,
    )
    storage_provider.read.return_value = b"different bytes"
    document_repository.get_by_identity.return_value = None
    service = SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=AsyncMock(spec=AsyncSession),
    )

    with pytest.raises(ValueError, match="checksum conflict"):
        await service.ingest([_document()])

    document_repository.create_or_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingestion_rejects_noncanonical_identity_before_object_storage_write() -> (
    None
):
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    malformed_document = RetrievedDocument(
        identity=FilingDocumentIdentity(
            cik="320193",
            accession_number=document.identity.accession_number,
            document_name="nested/aapl-20241228.htm",
        ),
        filing_metadata=document.filing_metadata,
        content=document.content,
        content_length=document.content_length,
        content_type=document.content_type,
        downloaded_at=document.downloaded_at,
        sha256=document.sha256,
        source_url=document.source_url,
    )

    with pytest.raises(ValueError, match="CIK must be a canonical"):
        await SecFilingIngestionService(
            storage_provider, document_repository, session=AsyncMock(spec=AsyncSession)
        ).ingest([malformed_document])

    storage_provider.write_if_absent.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingestion_rejects_a_repository_checksum_conflict() -> None:
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    document = _document()
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri="s3://investment-agent/new-document",
        created=True,
    )
    document_repository.create_or_get.side_effect = FilingDocumentConflictError(
        cik=document.identity.cik,
        accession_number=document.identity.accession_number,
        document_name=document.identity.document_name,
        existing_checksum="different-checksum",
        incoming_checksum=document.sha256,
    )
    document_repository.get_by_identity.return_value = None
    service = SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=AsyncMock(spec=AsyncSession),
    )

    with pytest.raises(ValueError, match="checksum conflict"):
        await service.ingest([document])


@pytest.mark.asyncio
async def test_ingestion_retrieves_persisted_bytes_with_metadata_and_lineage(
    get_session,
) -> None:
    storage_provider = InMemoryObjectStorage()
    repository = SecFilingDocumentRepository(get_session)
    document = _document()
    service = SecFilingIngestionService(
        storage_provider, repository, session=get_session
    )

    persisted = await service.ingest([document])
    metadata = await repository.get_by_identity(
        document.identity.cik,
        document.identity.accession_number,
        document.identity.document_name,
    )

    assert metadata is not None
    assert await storage_provider.read(metadata.object_key) == document.content
    assert metadata.content_sha256 == document.sha256
    assert metadata.source_url == document.source_url
    assert metadata.submission_metadata == document.filing_metadata.submission_metadata
    assert persisted[0].id == metadata.id

    await service.ingest([document])

    assert await get_session.scalar(select(func.count(SecFilingDocument.id))) == 1


async def test_failed_reingestion_preserves_original_source_bytes(get_session):
    storage = InMemoryObjectStorage()
    repository = SecFilingDocumentRepository(get_session)
    service = SecFilingIngestionService(storage, repository, session=get_session)
    original = _document()
    stored = (await service.ingest([original]))[0]
    different_bytes = b"<html>changed annual report</html>"
    conflicting = replace(
        original,
        content=different_bytes,
        content_length=len(different_bytes),
        sha256=sha256(different_bytes).hexdigest(),
    )

    with pytest.raises(FilingDocumentConflictError):
        await service.ingest([conflicting])

    assert await storage.read(stored.object_key) == original.content
    metadata = await repository.get_by_identity(
        original.identity.cik,
        original.identity.accession_number,
        original.identity.document_name,
    )
    assert metadata is not None
    reused = await SecFilingIngestionService(
        storage, repository, session=get_session
    ).reuse_existing([metadata])
    assert reused[0].id == stored.id
    assert reused[0].content_sha256 == original.sha256


@pytest.mark.asyncio
async def test_ingestion_keeps_completed_documents_durable_when_a_batch_item_fails_and_retries() -> (
    None
):
    session = AsyncMock(spec=AsyncSession)
    storage_provider = AsyncMock(spec=ObjectStorage)
    document_repository = AsyncMock(spec=SecFilingDocumentRepository)
    first_document = _document()
    second_document = _next_document(first_document)
    third_document = replace(
        _next_document(first_document),
        identity=FilingDocumentIdentity(
            cik=first_document.identity.cik,
            accession_number="0000320193-25-000003",
            document_name="aapl-20250628.htm",
        ),
    )

    def stored_document(document: RetrievedDocument, id: int) -> SimpleNamespace:
        return SimpleNamespace(
            id=id,
            cik=document.identity.cik,
            accession_number=document.identity.accession_number,
            document_name=document.identity.document_name,
            form_type=document.filing_metadata.form_type,
            filing_date=document.filing_metadata.filing_date,
            object_key=SecFilingIngestionService(
                storage_provider,
                document_repository,
                session=session,
            ).construct_raw_object_key(document),
            object_uri=f"memory://{document.identity.document_name}",
            content_sha256=document.sha256,
            content_length=document.content_length,
            content_type=document.content_type,
            source_url=document.source_url,
            downloaded_at=document.downloaded_at,
            submission_metadata=document.filing_metadata.submission_metadata,
        )

    persisted_first = stored_document(first_document, 17)
    document_repository.get_by_identity.side_effect = [None, None]
    document_repository.create_or_get.return_value = persisted_first
    storage_provider.write_if_absent.side_effect = [
        PutIfAbsentResult(uri="memory://first", created=True),
        OSError("storage unavailable"),
    ]
    storage_provider.read.return_value = first_document.content
    service = SecFilingIngestionService(
        storage_provider,
        document_repository,
        session=session,
    )

    with pytest.raises(OSError, match="storage unavailable"):
        await service.ingest([first_document, second_document, third_document])

    assert document_repository.create_or_get.await_count == 1
    session.commit.assert_awaited_once()
    assert storage_provider.write_if_absent.await_count == 2

    persisted_second = stored_document(second_document, 18)
    persisted_third = stored_document(third_document, 19)
    document_repository.reset_mock()
    session.reset_mock()
    document_repository.get_by_identity.side_effect = [persisted_first, None, None]
    document_repository.create_or_get.side_effect = [persisted_second, persisted_third]
    storage_provider.reset_mock()
    storage_provider.write_if_absent.side_effect = None
    storage_provider.write_if_absent.return_value = PutIfAbsentResult(
        uri="memory://second", created=True
    )
    storage_provider.read.side_effect = [
        first_document.content,
        second_document.content,
        third_document.content,
    ]

    persisted = await service.ingest([first_document, second_document, third_document])

    assert [document.id for document in persisted] == [17, 18, 19]
    assert storage_provider.write_if_absent.await_args_list[0].args == (
        service.construct_raw_object_key(second_document),
        second_document.content,
    )
    assert storage_provider.write_if_absent.await_args_list[1].args == (
        service.construct_raw_object_key(third_document),
        third_document.content,
    )
    assert session.commit.await_count == 3
