"""Pinned SEC evaluation document resolution."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import select, func

from app.domain.sec_filings import (
    CanonicalFilingDocumentIdentity,
    CreateSecFilingDocument,
)
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
)
from evaluation.sec_retrieval.resolver import (
    PinnedDocumentResolutionError,
    resolve_pinned_documents,
)
from database.research_jobs.models import ResearchJob
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.documents.models import SecFilingProcessingJob


def _entry(number: str, sha: str) -> dict[str, str]:
    return {
        "cik": "0000320193",
        "accession_number": f"0000320193-25-{number}",
        "document_name": f"document-{number}.htm",
        "document_sha256": sha,
    }


def _manifest(*entries: dict[str, str]) -> EvaluationDocumentSet:
    return EvaluationDocumentSet.model_validate(
        {"document_set_id": "pinned", "version": "v1", "documents": entries}
    )


@dataclass
class StoredDocument:
    id: int
    cik: str
    accession_number: str
    document_name: str
    form_type: str
    content_sha256: str
    object_key: str
    object_uri: str


class Lookup:
    def __init__(self, documents: list[StoredDocument]) -> None:
        self.documents = documents
        self.calls = 0

    async def get_by_identities(
        self, identities: list[CanonicalFilingDocumentIdentity]
    ) -> list[StoredDocument]:
        self.calls += 1
        return self.documents


def _stored(entry: dict[str, str], document_id: int = 1) -> StoredDocument:
    return StoredDocument(
        id=document_id,
        cik=entry["cik"],
        accession_number=entry["accession_number"],
        document_name=entry["document_name"],
        form_type="10-K",
        content_sha256=entry["document_sha256"],
        object_key=f"sec/{document_id}.htm",
        object_uri=f"s3://evidence/sec/{document_id}.htm",
    )


@pytest.mark.asyncio
async def test_resolves_existing_documents_in_manifest_order_without_writes() -> None:
    first, second = _entry("000001", "a" * 64), _entry("000002", "b" * 64)
    repository = Lookup([_stored(second, 22), _stored(first, 11)])

    with patch(
        "app.external_apis.adapters.sec_edgar.acquisition.SECEdgarAcquisition.acquire"
    ) as acquire:
        resolved = await resolve_pinned_documents(_manifest(first, second), repository)
    acquire.assert_not_called()

    assert [item.document_id for item in resolved] == [11, 22]
    assert resolved[0].document_sha256 == "a" * 64
    assert resolved[0].object_uri == "s3://evidence/sec/11.htm"
    assert resolved[0].form_type == "10-K"
    assert not hasattr(resolved[0], "_sa_instance_state")
    assert repository.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda document: None, "missing"),
        (lambda document: setattr(document, "content_sha256", "b" * 64), "SHA-256"),
        (lambda document: setattr(document, "object_key", ""), "provenance"),
        (lambda document: setattr(document, "object_uri", ""), "provenance"),
        (
            lambda document: setattr(document, "document_name", "wrong.htm"),
            "identity mismatch",
        ),
    ],
)
async def test_rejects_unresolvable_document(change, message: str) -> None:
    entry = _entry("000001", "a" * 64)
    document = _stored(entry)
    change(document)
    found = [] if message == "missing" else [document]
    repository = Lookup(found)

    with pytest.raises(PinnedDocumentResolutionError, match=message):
        await resolve_pinned_documents(_manifest(entry), repository)


def test_duplicate_manifest_identity_is_rejected_before_resolution() -> None:
    entry = _entry("000001", "a" * 64)
    with pytest.raises(ValidationError, match="document identities must be unique"):
        _manifest(entry, entry)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_repository_resolution_only_reads_existing_documents(get_session) -> None:
    entry = _entry("000001", "a" * 64)
    repository = SecFilingDocumentRepository(get_session)
    created = await repository.create_or_get(
        CreateSecFilingDocument(
            cik=entry["cik"],
            accession_number=entry["accession_number"],
            document_name=entry["document_name"],
            form_type="10-K",
            filing_date=date(2025, 2, 1),
            object_key="sec/pinned-test.htm",
            object_uri="s3://evidence/sec/pinned-test.htm",
            content_sha256=entry["document_sha256"],
            content_length=10,
            content_type="text/html",
            source_url="https://www.sec.gov/Archives/pinned-test.htm",
            downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
            submission_metadata={},
        )
    )
    get_session.expunge_all()
    research_jobs_before = await get_session.scalar(
        select(func.count()).select_from(ResearchJob)
    )
    processing_jobs_before = await get_session.scalar(
        select(func.count()).select_from(SecFilingProcessingJob)
    )

    resolved = await resolve_pinned_documents(_manifest(entry), repository)

    assert resolved[0].document_id == created.id
    assert resolved[0].form_type == "10-K"
    assert (
        await get_session.scalar(select(func.count()).select_from(ResearchJob))
        == research_jobs_before
    )
    assert (
        await get_session.scalar(
            select(func.count()).select_from(SecFilingProcessingJob)
        )
        == processing_jobs_before
    )
    assert not get_session.new
