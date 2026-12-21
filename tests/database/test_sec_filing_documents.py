"""Integration tests for joined Document persistence."""

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.domain.sec_filings import (
    CanonicalFilingDocumentIdentity,
    CreateSecFilingDocument,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.documents.models import Document, DocumentType, SecFilingDocument


async def _document_count(session):
    """Count saved SEC filing documents in this test's private schema."""
    return await session.scalar(select(func.count(SecFilingDocument.id)))


def _request(
    *,
    sha256: str = "a" * 64,
    object_key: str = "documents/sec_edgar/aapl-20241228.htm",
) -> CreateSecFilingDocument:
    return CreateSecFilingDocument(
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="aapl-20241228.htm",
        form_type="10-K",
        filing_date=date(2025, 2, 1),
        object_key=object_key,
        object_uri=f"s3://investment-agent/{object_key}",
        content_sha256=sha256,
        content_length=26,
        content_type="text/html",
        source_url="https://www.sec.gov/Archives/example.htm",
        downloaded_at=datetime(2025, 2, 1, 12, 30, tzinfo=timezone.utc),
        submission_metadata={
            "primaryDocument": "aapl-20241228.htm",
            "reportDate": "2024-12-28",
        },
    )


@pytest.mark.asyncio
async def test_create_persists_common_provenance_and_sec_subtype_metadata(
    get_session,
) -> None:
    repository = SecFilingDocumentRepository(get_session)

    created = await repository.create_or_get(_request())

    assert created.id is not None
    assert created.document_type is DocumentType.SEC_FILING
    assert created.object_key == "documents/sec_edgar/aapl-20241228.htm"
    assert created.object_uri == (
        "s3://investment-agent/documents/sec_edgar/aapl-20241228.htm"
    )
    assert created.content_sha256 == "a" * 64
    assert created.content_length == 26
    assert created.content_type == "text/html"
    assert created.source_url == "https://www.sec.gov/Archives/example.htm"
    assert created.downloaded_at == datetime(2025, 2, 1, 12, 30, tzinfo=timezone.utc)
    assert created.ingested_at is not None
    assert created.cik == "0000320193"
    assert created.accession_number == "0000320193-25-000001"
    assert created.document_name == "aapl-20241228.htm"
    assert created.form_type == "10-K"
    assert created.filing_date == date(2025, 2, 1)
    assert created.submission_metadata["reportDate"] == "2024-12-28"


@pytest.mark.asyncio
async def test_document_query_polymorphically_loads_sec_filing_subtype(
    get_session,
) -> None:
    repository = SecFilingDocumentRepository(get_session)
    created = await repository.create_or_get(_request())
    get_session.expunge_all()

    loaded = await get_session.scalar(select(Document).where(Document.id == created.id))

    assert isinstance(loaded, SecFilingDocument)
    assert loaded.document_type is DocumentType.SEC_FILING
    assert loaded.cik == "0000320193"


@pytest.mark.asyncio
async def test_create_or_get_reuses_identity_without_overwriting_provenance(
    get_session,
) -> None:
    repository = SecFilingDocumentRepository(get_session)
    created = await repository.create_or_get(_request())
    changed_metadata = _request().model_copy(
        update={
            "object_uri": "s3://another-bucket/replaced.htm",
            "source_url": "https://example.invalid/replaced.htm",
            "submission_metadata": {"primaryDocument": "replacement.htm"},
        }
    )

    reused = await repository.create_or_get(changed_metadata)

    assert reused.id == created.id
    assert reused.object_uri == (
        "s3://investment-agent/documents/sec_edgar/aapl-20241228.htm"
    )
    assert reused.source_url == "https://www.sec.gov/Archives/example.htm"
    assert reused.submission_metadata["primaryDocument"] == "aapl-20241228.htm"
    assert await _document_count(get_session) == 1


@pytest.mark.asyncio
async def test_get_by_identities_returns_all_matching_documents_in_one_lookup(
    get_session,
) -> None:
    repository = SecFilingDocumentRepository(get_session)
    first = await repository.create_or_get(_request())
    second_request = _request(
        object_key="documents/sec_edgar/aapl-20250329.htm"
    ).model_copy(
        update={
            "accession_number": "0000320193-25-000002",
            "document_name": "aapl-20250329.htm",
        }
    )
    second = await repository.create_or_get(second_request)

    found = await repository.get_by_identities(
        [
            CanonicalFilingDocumentIdentity(
                cik=first.cik,
                accession_number=first.accession_number,
                document_name=first.document_name,
            ),
            CanonicalFilingDocumentIdentity(
                cik=second.cik,
                accession_number=second.accession_number,
                document_name=second.document_name,
            ),
            CanonicalFilingDocumentIdentity(
                cik="0000320193",
                accession_number="0000320193-25-999999",
                document_name="missing.htm",
            ),
        ]
    )

    assert {document.id for document in found} == {first.id, second.id}


@pytest.mark.parametrize(
    ("changed_provenance", "message", "persisted_attribute", "expected_value"),
    [
        ({"content_sha256": "b" * 64}, "checksum conflict", "content_sha256", "a" * 64),
        ({"content_length": 27}, "content-length conflict", "content_length", 26),
    ],
    ids=["checksum", "content-length"],
)
@pytest.mark.asyncio
async def test_create_or_get_rejects_conflicting_provenance_without_mutating_evidence(
    get_session,
    changed_provenance: dict[str, str | int],
    message: str,
    persisted_attribute: str,
    expected_value: str | int,
) -> None:
    repository = SecFilingDocumentRepository(get_session)
    created = await repository.create_or_get(_request())
    conflicting_request = _request().model_copy(update=changed_provenance)

    with pytest.raises(ValueError, match=message):
        await repository.create_or_get(conflicting_request)

    assert getattr(created, persisted_attribute) == expected_value
    assert await _document_count(get_session) == 1


@pytest.mark.asyncio
async def test_document_type_rejects_values_outside_the_defined_set(
    get_session,
) -> None:
    statement = text(
        "INSERT INTO documents "
        "(document_type, object_key, object_uri, content_sha256, content_length, "
        "content_type, source_url, downloaded_at) VALUES "
        "('unknown', 'unknown', 's3://evidence/unknown', :checksum, 1, NULL, "
        "'https://example.com/unknown', now())"
    )

    with pytest.raises(IntegrityError):
        async with get_session.begin_nested():
            await get_session.execute(statement, {"checksum": "c" * 64})


@pytest.mark.asyncio
async def test_object_key_cannot_be_reused_by_a_different_sec_identity(
    get_session,
) -> None:
    repository = SecFilingDocumentRepository(get_session)
    await repository.create_or_get(_request())
    conflicting_identity = _request().model_copy(
        update={
            "accession_number": "0000320193-25-000002",
            "document_name": "aapl-20241229.htm",
        }
    )

    with pytest.raises(IntegrityError):
        await repository.create_or_get(conflicting_identity)

    assert await _document_count(get_session) == 1
