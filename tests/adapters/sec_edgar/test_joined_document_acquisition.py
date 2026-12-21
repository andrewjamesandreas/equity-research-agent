"""End-to-end acquisition behaviour for joined SEC Filing Documents."""

from datetime import date, datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
)
from app.external_apis.adapters.sec_edgar.http_client import SecEdgarHttpClient
from app.domain.sec_filings import (
    CanonicalFilingDocumentIdentity,
    DurableSecFilingDocument,
)
from app.services.documents.sec_edgar import ingestion
from app.external_apis.adapters.object_storage import ObjectStorage, PutIfAbsentResult
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository


def _response(
    url: str,
    *,
    json: object | None = None,
    content: bytes = b"",
    content_type: str | None = None,
) -> Response:
    if json is not None:
        return Response(200, json=json, request=Request("GET", url))
    headers = {"content-type": content_type} if content_type else {}
    return Response(200, content=content, headers=headers, request=Request("GET", url))


def _recent_filings() -> dict[str, list[str]]:
    return {
        "accessionNumber": ["0000320193-25-000001"],
        "filingDate": ["2025-02-01"],
        "reportDate": ["2024-12-31"],
        "acceptanceDateTime": ["2025-02-01T16:30:00.000Z"],
        "act": ["34"],
        "form": ["10-K"],
        "fileNumber": ["001-36743"],
        "filmNumber": ["25612345"],
        "core_type": ["10-K"],
        "primaryDocument": ["aapl-20241228.htm"],
        "primaryDocDescription": ["10-K"],
        "items": [""],
        "isXBRL": ["1"],
        "isInlineXBRL": ["1"],
    }


def _stored_document(*, content: bytes) -> SimpleNamespace:
    return SimpleNamespace(
        id=17,
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="aapl-20241228.htm",
        form_type="10-K",
        filing_date=date(2025, 2, 1),
        object_key=(
            "documents/sec_edgar/cik=0000320193/"
            "accession=0000320193-25-000001/aapl-20241228.htm"
        ),
        object_uri="s3://investment-agent/aapl-20241228.htm",
        content_sha256=sha256(content).hexdigest(),
        content_length=len(content),
        content_type="text/html",
        source_url="https://www.sec.gov/Archives/example.htm",
        downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
        submission_metadata={"primary_document": "aapl-20241228.htm"},
    )


async def _ingest(
    client: AsyncMock, storage: AsyncMock, repository: AsyncMock
) -> list[DurableSecFilingDocument]:
    client.__aenter__.return_value = client
    with (
        patch.object(ingestion, "SecEdgarHttpClient", return_value=client),
        patch.object(ingestion, "SecFilingDocumentRepository", return_value=repository),
    ):
        return await ingestion.ingest_filings(
            "AAPL",
            FilingSelectionPolicy(forms=frozenset({"10-K"})),
            storage=storage,
            session=AsyncMock(spec=AsyncSession),
        )


@pytest.mark.asyncio
async def test_ingest_filings_reuses_joined_document_without_document_http_request() -> (
    None
):
    content = b"<html>authoritative annual report</html>"
    stored = _stored_document(content=content)
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.side_effect = [
        _response(
            "https://www.sec.gov/files/company_tickers.json",
            json={"0": {"ticker": "AAPL", "cik_str": 320193}},
        ),
        _response(
            "https://data.sec.gov/submissions/CIK0000320193.json",
            json={"filings": {"recent": _recent_filings()}},
        ),
    ]
    storage = AsyncMock(spec=ObjectStorage)
    storage.read.return_value = content
    repository = AsyncMock(spec=SecFilingDocumentRepository)
    repository.get_by_identities.return_value = [stored]

    documents = await _ingest(client, storage, repository)

    assert [document.id for document in documents] == [17]
    assert client.get.await_count == 2
    repository.get_by_identities.assert_awaited_once_with(
        [
            CanonicalFilingDocumentIdentity(
                cik="0000320193",
                accession_number="0000320193-25-000001",
                document_name="aapl-20241228.htm",
            )
        ]
    )
    assert [call.args[0] for call in client.get.await_args_list] == [
        "https://www.sec.gov/files/company_tickers.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
    ]
    storage.write_if_absent.assert_not_awaited()
    repository.create_or_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingest_filings_persists_missing_joined_document_with_complete_provenance() -> (
    None
):
    content = b"<html>annual report</html>"
    document_url = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019325000001/aapl-20241228.htm"
    )
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.side_effect = [
        _response(
            "https://www.sec.gov/files/company_tickers.json",
            json={"0": {"ticker": "AAPL", "cik_str": 320193}},
        ),
        _response(
            "https://data.sec.gov/submissions/CIK0000320193.json",
            json={"filings": {"recent": _recent_filings()}},
        ),
        _response(document_url, content=content, content_type="text/html"),
    ]
    storage = AsyncMock(spec=ObjectStorage)
    storage.write_if_absent.return_value = PutIfAbsentResult(
        uri="s3://investment-agent/aapl-20241228.htm",
        created=True,
    )
    storage.read.return_value = content
    repository = AsyncMock(spec=SecFilingDocumentRepository)
    repository.get_by_identities.return_value = []
    repository.get_by_identity.return_value = None
    repository.create_or_get.return_value = _stored_document(content=content)

    documents = await _ingest(client, storage, repository)

    assert [document.id for document in documents] == [17]
    assert client.get.await_count == 3
    repository.get_by_identities.assert_awaited_once_with(
        [
            CanonicalFilingDocumentIdentity(
                cik="0000320193",
                accession_number="0000320193-25-000001",
                document_name="aapl-20241228.htm",
            )
        ]
    )
    request = repository.create_or_get.await_args.args[0]
    assert request.cik == "0000320193"
    assert request.accession_number == "0000320193-25-000001"
    assert request.document_name == "aapl-20241228.htm"
    assert request.form_type == "10-K"
    assert request.filing_date == date(2025, 2, 1)
    assert request.content_sha256 == sha256(content).hexdigest()
    assert request.content_length == len(content)
    assert request.content_type == "text/html"
    assert request.source_url == document_url
    assert request.downloaded_at.tzinfo is not None
    assert request.submission_metadata["report_date"] == "2024-12-31"
