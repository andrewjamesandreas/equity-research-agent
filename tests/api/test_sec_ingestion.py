"""Standalone SEC raw ingestion endpoint behavior with fake SEC responses."""

from contextlib import ExitStack
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.endpoints.sec import router
from app.api.auth import get_current_user
from app.api.dependencies import get_object_storage
from app.external_apis.adapters.object_storage import PutIfAbsentResult
from database.accounts.models import UserTable
from database.session import get_db

CONTENT = b"<html>annual report</html>"
AS_OF = "2025-02-02T00:00:00Z"
ACCESSION = "0000320193-25-000001"
DOCUMENT_NAME = "aapl.htm"
RECENT = {
    "accessionNumber": [ACCESSION],
    "filingDate": ["2025-02-01"],
    "reportDate": ["2024-12-31"],
    "acceptanceDateTime": ["2025-02-01T16:30:00.000Z"],
    "act": ["34"],
    "form": ["10-K"],
    "fileNumber": ["001-36743"],
    "filmNumber": ["25612345"],
    "core_type": ["10-K"],
    "primaryDocument": [DOCUMENT_NAME],
    "primaryDocDescription": ["10-K"],
    "items": [""],
    "isXBRL": [1],
    "isInlineXBRL": [0],
}


class FakeSecClient:
    def __init__(self) -> None:
        self.requested_urls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def get(self, url: str) -> Response:
        self.requested_urls.append(url)
        request = Request("GET", url)
        if url.endswith("company_tickers.json"):
            return Response(
                200, json={"0": {"ticker": "AAPL", "cik_str": 320193}}, request=request
            )
        if url.endswith("CIK0000320193.json"):
            return Response(200, json={"filings": {"recent": RECENT}}, request=request)
        return Response(
            200, content=CONTENT, headers={"content-type": "text/html"}, request=request
        )


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.write_count = 0

    async def write_if_absent(self, key: str, content: bytes) -> PutIfAbsentResult:
        if key in self.objects:
            return PutIfAbsentResult(uri=f"memory://{key}", created=False)
        self.objects[key] = content
        self.write_count += 1
        return PutIfAbsentResult(uri=f"memory://{key}", created=True)

    async def read(self, key: str) -> bytes:
        return self.objects[key]


class FakeDocumentRepository:
    def __init__(self) -> None:
        self.document: SimpleNamespace | None = None
        self.create_count = 0

    async def get_by_identities(self, identities):
        return [self.document] if self.document is not None else []

    async def get_by_identity(self, *identity):
        return self.document

    async def create_or_get(self, request):
        self.create_count += 1
        self.document = SimpleNamespace(id=17, **request.model_dump())
        return self.document


@pytest.fixture
def sec_endpoint():
    app = FastAPI()
    app.include_router(router)
    client = FakeSecClient()
    storage = FakeStorage()
    repository = FakeDocumentRepository()
    app.dependency_overrides[get_current_user] = lambda: UserTable(
        id="user", is_trial=False
    )
    app.dependency_overrides[get_db] = lambda: AsyncMock(spec=AsyncSession)
    app.dependency_overrides[get_object_storage] = lambda: storage

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "app.services.documents.sec_edgar.ingestion.SecEdgarHttpClient",
                return_value=client,
            )
        )
        stack.enter_context(
            patch(
                "app.services.documents.sec_edgar.ingestion.SecFilingDocumentRepository",
                return_value=repository,
            )
        )
        processing = stack.enter_context(
            patch("app.api.endpoints.sec.run_sec_filing_processing_task.kiq")
        )
        analysis = stack.enter_context(
            patch("app.api.endpoints.research_jobs.run_analysis_task.kiq")
        )
        processing_jobs = stack.enter_context(
            patch(
                "app.services.documents.sec_edgar.processing.SecFilingProcessingJobRepository"
            )
        )
        research_jobs = stack.enter_context(
            patch("database.crud.research_jobs.jobs.ResearchJobRepository")
        )
        chunking = stack.enter_context(
            patch(
                "app.services.documents.sec_edgar.chunker.RegulatoryFilingChunkingService"
            )
        )
        embeddings = stack.enter_context(
            patch(
                "app.services.documents.sec_edgar.embeddings.SecFilingEmbeddingService"
            )
        )
        yield SimpleNamespace(
            app=app,
            client=client,
            storage=storage,
            repository=repository,
            downstream=(
                processing,
                analysis,
                processing_jobs,
                research_jobs,
                chunking,
                embeddings,
            ),
        )


@pytest.mark.asyncio
async def test_ingestion_returns_stored_identity_and_policy(sec_endpoint):
    async with AsyncClient(
        transport=ASGITransport(app=sec_endpoint.app), base_url="http://test"
    ) as http:
        response = await http.post(
            "/sec-filings/ingest", json={"ticker": " aapl ", "as_of": AS_OF}
        )

    assert response.status_code == 200
    assert response.json()["ticker"] == "AAPL"
    assert response.json()["selection_policy"]["as_of"] == AS_OF
    assert response.json()["documents"] == [
        {
            "cik": "0000320193",
            "accession_number": ACCESSION,
            "document_name": DOCUMENT_NAME,
            "content_sha256": sha256(CONTENT).hexdigest(),
        }
    ]
    assert sec_endpoint.storage.write_count == 1
    assert sec_endpoint.repository.create_count == 1
    assert len(sec_endpoint.client.requested_urls) == 3
    for downstream in sec_endpoint.downstream:
        downstream.assert_not_called()


@pytest.mark.asyncio
async def test_repeated_ingestion_reuses_raw_document(sec_endpoint):
    async with AsyncClient(
        transport=ASGITransport(app=sec_endpoint.app), base_url="http://test"
    ) as http:
        first = await http.post("/sec-filings/ingest", json={"ticker": "AAPL"})
        second = await http.post("/sec-filings/ingest", json={"ticker": "AAPL"})

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert sec_endpoint.storage.write_count == 1
    assert sec_endpoint.repository.create_count == 1
    assert (
        len(sec_endpoint.client.requested_urls) == 5
    )  # two metadata requests per call


@pytest.mark.asyncio
async def test_ingestion_rejects_conflicting_stored_checksum(sec_endpoint):
    async with AsyncClient(
        transport=ASGITransport(app=sec_endpoint.app), base_url="http://test"
    ) as http:
        first = await http.post("/sec-filings/ingest", json={"ticker": "AAPL"})
        assert first.status_code == 200
        document = sec_endpoint.repository.document
        assert document is not None
        sec_endpoint.storage.objects[document.object_key] = b"changed"
        conflict = await http.post("/sec-filings/ingest", json={"ticker": "AAPL"})

    assert conflict.status_code == 409
    assert "checksum conflict" in conflict.json()["detail"]
