"""Public workflow tests for durable SEC filing processing."""

from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingDocumentUnavailableError,
    FilingMetadata,
    SelectedFilingDocument,
)
from app.services.documents.sec_edgar.processing import (
    SecFilingProcessingService,
    run_sec_filing_processing_job,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    load_retrieval_configuration,
)
from database.documents.models import (
    SecFilingProcessingJobStatus,
    UnsearchableFilingCause,
)


def _selection(name: str) -> SelectedFilingDocument:
    return SelectedFilingDocument(
        identity=FilingDocumentIdentity("0000320193", "0000320193-24-000001", name),
        filing_metadata=FilingMetadata(
            "10-K", "2024-11-01", {"acceptance_date_time": "2024-11-01T16:30:00Z"}
        ),
    )


@dataclass
class _Document:
    id: int
    cik: str
    accession_number: str
    document_name: str


@dataclass
class _Job:
    id: str = "job-1"
    ticker: str = "AAPL"
    selected: list[SelectedFilingDocument] = field(default_factory=list)
    documents: list[_Document] = field(default_factory=list)
    status: SecFilingProcessingJobStatus = SecFilingProcessingJobStatus.RUNNING
    counts: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    unsearchable_accession: str | None = None
    unsearchable_cause: UnsearchableFilingCause | None = None
    unavailable: list[tuple[SelectedFilingDocument, str]] = field(default_factory=list)


class _Jobs:
    def __init__(self) -> None:
        self.job = _Job()

    async def record_selected(self, job_id, selections):
        assert job_id == self.job.id
        self.job.selected = list(selections)

    async def exclude_unavailable(self, job_id, unavailable):
        assert job_id == self.job.id
        self.job.unavailable = list(unavailable)

    async def associate_documents(self, job_id, documents):
        assert job_id == self.job.id
        self.job.documents = list(documents)

    async def complete(self, job_id, **counts):
        assert job_id == self.job.id
        self.job.status = SecFilingProcessingJobStatus.COMPLETED
        self.job.counts = counts
        return self.job

    async def fail(
        self, job_id, error, *, unsearchable_accession=None, unsearchable_cause=None
    ):
        assert job_id == self.job.id
        self.job.status = SecFilingProcessingJobStatus.FAILED
        self.job.error = error
        self.job.unsearchable_accession = unsearchable_accession
        self.job.unsearchable_cause = unsearchable_cause
        return self.job


class _Acquisition:
    def __init__(self, selections, retrieved=()):
        self.selections = list(selections)
        self.retrieved = list(retrieved)
        self.retrieved_selections = None

    async def select(self):
        return self.selections

    async def retrieve_documents(self, selections):
        self.retrieved_selections = list(selections)
        return self.retrieved


class _Ingestion:
    def __init__(self, existing=(), created=()):
        self.existing = list(existing)
        self.created = list(created)
        self.reused = None

    async def find_existing(self, _identities):
        return self.existing

    async def reuse_existing(self, documents):
        self.reused = list(documents)
        return documents

    async def ingest(self, _retrieved):
        return self.created


class _Chunker:
    def __init__(self, failing_document_id=None):
        self.calls = []
        self.policies = []
        self.failing_document_id = failing_document_id

    async def chunk(self, document_id, **_kwargs):
        self.calls.append(document_id)
        self.policies.append(_kwargs["chunking_policy"])
        if document_id == self.failing_document_id:
            raise RuntimeError("cannot parse filing")
        return SimpleNamespace(
            document_id=document_id,
            reused=False,
            chunks=(
                SimpleNamespace(
                    chunk_payload=SimpleNamespace(chunk_id=f"{document_id}-a")
                ),
                SimpleNamespace(
                    chunk_payload=SimpleNamespace(chunk_id=f"{document_id}-b")
                ),
            ),
        )

    async def ensure_chunked(self, document_id, **kwargs):
        return await self.chunk(document_id, **kwargs)


class _Embedder:
    def __init__(self):
        self.calls = []

    async def create_embeddings(self, chunks):
        self.calls.append(chunks.document_id)

    async def ensure_embeddings(self, chunks):
        await self.create_embeddings(chunks)
        return False


class _SelectionFailureAcquisition(_Acquisition):
    async def select(self):
        raise RuntimeError("SEC submissions unavailable")


def _filing(
    form: str, accession_suffix: str, filing_date: str
) -> SelectedFilingDocument:
    return SelectedFilingDocument(
        identity=FilingDocumentIdentity(
            "0001063761",
            f"0001104659-26-{accession_suffix}",
            f"spg-{accession_suffix}.htm",
        ),
        filing_metadata=FilingMetadata(
            form, filing_date, {"acceptance_date_time": f"{filing_date}T16:30:00Z"}
        ),
    )


class _PartlyUnavailableAcquisition(_Acquisition):
    """Serves every selection except those SEC keeps failing to return."""

    def __init__(self, selections, unavailable):
        super().__init__(selections)
        self.unavailable = {selection.identity for selection in unavailable}
        self.requested = []

    async def retrieve_documents(self, selections):
        (selection,) = selections
        self.requested.append(selection.identity)
        if selection.identity in self.unavailable:
            raise FilingDocumentUnavailableError(selection.identity, "HTTP 502")
        return [selection]


class _IngestRetrieved(_Ingestion):
    def __init__(self):
        super().__init__()
        self.next_id = 1

    async def ingest(self, retrieved):
        documents = []
        for selection in retrieved:
            documents.append(
                _Document(
                    self.next_id,
                    selection.identity.cik,
                    selection.identity.accession_number,
                    selection.identity.document_name,
                )
            )
            self.next_id += 1
        return documents


async def _process(
    acquisition, ingestion, chunker, embedder, jobs, *, settings=None
) -> _Job:
    """Process the fake claimed job and return it with its recorded outcome."""
    settings = settings or load_retrieval_configuration().execution_settings
    await SecFilingProcessingService(
        acquisition_factory=lambda ticker: acquisition,
        ingestion_service=ingestion,
        chunking_service=chunker,
        embedding_service=embedder,
        job_repository=jobs,
        session=AsyncMock(spec=AsyncSession),
        chunking_policy=settings.chunking_policy,
        embedding_policy=settings.embedding_policy,
    ).process_claimed_job(jobs.job)
    return jobs.job


@pytest.mark.parametrize("private", [False, True])
async def test_processing_chunks_with_the_resolved_chunking_policy(
    tmp_path, private
) -> None:
    configuration = load_retrieval_configuration()
    if private:
        payload = configuration.model_dump(mode="json", exclude={"execution_digest"})
        payload["execution_settings"]["chunking_policy"].update(
            version="private-v1", max_tokens=300, overlap_tokens=20
        )
        payload["execution_settings"]["embedding_policy"].update(
            version="private-v1", batch_size=16
        )
        path = tmp_path / "private.yaml"
        path.write_text(yaml.safe_dump(payload))
        configuration = load_retrieval_configuration(path)
        path.unlink()
    settings = configuration.execution_settings
    document = _Document(1, "0000320193", "0000320193-24-000001", "old.htm")
    chunker = _Chunker()
    job = await _process(
        _Acquisition([_selection("old.htm")]),
        _Ingestion(existing=[document]),
        chunker,
        _Embedder(),
        _Jobs(),
        settings=settings,
    )

    assert job.status is SecFilingProcessingJobStatus.COMPLETED
    assert chunker.policies == [settings.chunking_policy]


async def test_process_empty_selection_completes_with_zero_counts() -> None:
    job = await _process(
        _Acquisition([]), _Ingestion(), _Chunker(), _Embedder(), _Jobs()
    )

    assert job.status is SecFilingProcessingJobStatus.COMPLETED
    assert job.counts == {
        "selected_document_count": 0,
        "processed_document_count": 0,
        "chunk_count": 0,
        "embedding_count": 0,
    }
    assert job.selected == []


async def test_process_reuses_existing_and_ingests_only_missing_selected_documents() -> (
    None
):
    existing = _Document(1, "0000320193", "0000320193-24-000001", "old.htm")
    created = _Document(2, "0000320193", "0000320193-24-000001", "new.htm")
    selections = [_selection("old.htm"), _selection("new.htm")]
    acquisition = _Acquisition(selections, retrieved=[object()])
    ingestion = _Ingestion(existing=[existing], created=[created])
    chunker = _Chunker()
    embedder = _Embedder()

    job = await _process(acquisition, ingestion, chunker, embedder, _Jobs())

    assert ingestion.reused == [existing]
    assert acquisition.retrieved_selections == [_selection("new.htm")]
    assert chunker.calls == [1, 2]
    assert embedder.calls == [1, 2]
    assert job.counts == {
        "selected_document_count": 2,
        "processed_document_count": 2,
        "chunk_count": 4,
        "embedding_count": 4,
    }


async def test_process_marks_job_failed_when_one_selected_document_fails() -> None:
    document = _Document(9, "0000320193", "0000320193-24-000001", "bad.htm")

    job = await _process(
        _Acquisition([_selection("bad.htm")]),
        _Ingestion(existing=[document]),
        _Chunker(failing_document_id=9),
        _Embedder(),
        _Jobs(),
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert job.error == "RuntimeError: cannot parse filing"
    assert job.unsearchable_accession == document.accession_number
    assert job.unsearchable_cause is None


async def test_process_records_acquisition_failure_before_documents() -> None:
    job = await _process(
        _SelectionFailureAcquisition([]), _Ingestion(), _Chunker(), _Embedder(), _Jobs()
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert job.documents == []
    assert job.error == "RuntimeError: SEC submissions unavailable"
    assert job.unsearchable_accession is None


async def test_queued_job_records_setup_failure_without_live_dependencies() -> None:
    """Worker setup errors become the claimed job's durable failed outcome."""

    job = SimpleNamespace(
        id="job-1",
        filing_selection_policy={},
        chunking_policy={},
        embedding_policy={},
    )
    repository = SimpleNamespace(
        claim_pending_job=AsyncMock(return_value=job),
        fail=AsyncMock(),
    )

    session = AsyncMock(spec=AsyncSession)

    class _SessionContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return None

    with (
        patch(
            "app.services.documents.sec_edgar.processing.async_session_factory",
            return_value=_SessionContext(),
        ),
        patch(
            "app.services.documents.sec_edgar.processing.SecFilingProcessingJobRepository",
            return_value=repository,
        ),
        patch(
            "app.services.documents.sec_edgar.processing.FilingSelectionPolicy.model_validate"
        ),
        patch(
            "app.services.documents.sec_edgar.processing.ChunkingPolicy.model_validate"
        ),
        patch(
            "app.services.documents.sec_edgar.processing.EmbeddingPolicy.model_validate"
        ),
        patch(
            "app.services.documents.sec_edgar.processing.object_storage_from_settings",
            side_effect=RuntimeError("storage unavailable"),
        ),
    ):
        await run_sec_filing_processing_job(job.id)

    repository.fail.assert_awaited_once_with(
        job.id, "RuntimeError: storage unavailable"
    )
    # The claim, then the failure, each commit before the worker returns.
    assert session.commit.await_count == 2


async def test_process_skips_unavailable_older_filing_and_completes_with_the_rest() -> (
    None
):
    annual = _filing("10-K", "000010", "2026-02-10")
    quarterly = _filing("10-Q", "000020", "2026-11-04")
    old_event = _filing("8-K", "000005", "2026-01-28")
    chunker = _Chunker()

    job = await _process(
        _PartlyUnavailableAcquisition([annual, old_event, quarterly], [old_event]),
        _IngestRetrieved(),
        chunker,
        _Embedder(),
        _Jobs(),
    )

    assert job.status is SecFilingProcessingJobStatus.COMPLETED
    assert job.counts["selected_document_count"] == 2
    assert job.unavailable == [(old_event, "HTTP 502")]
    assert [document.accession_number for document in job.documents] == [
        annual.identity.accession_number,
        quarterly.identity.accession_number,
    ]
    assert chunker.calls == [1, 2]


@pytest.mark.parametrize("form", ["10-K", "10-Q"])
async def test_process_fails_when_the_latest_annual_or_quarterly_report_is_unavailable(
    form, caplog
) -> None:
    older = _filing(form, "000001", "2025-02-10")
    latest = _filing(form, "000002", "2026-02-10")
    event = _filing("8-K", "000003", "2026-03-01")

    job = await _process(
        _PartlyUnavailableAcquisition([older, event, latest], [latest, event]),
        _IngestRetrieved(),
        _Chunker(),
        _Embedder(),
        _Jobs(),
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert job.unsearchable_accession == latest.identity.accession_number
    assert job.unsearchable_cause is UnsearchableFilingCause.SEC_UNAVAILABLE
    assert f"Required {form}" in (job.error or "")
    assert job.unavailable == []
    assert all(
        selection.identity.accession_number in caplog.text
        for selection in (latest, event)
    )


async def test_process_fails_when_every_selected_filing_is_unavailable() -> None:
    events = [
        _filing("8-K", "000001", "2026-03-01"),
        _filing("8-K", "000002", "2026-06-01"),
    ]

    job = await _process(
        _PartlyUnavailableAcquisition(events, events),
        _IngestRetrieved(),
        _Chunker(),
        _Embedder(),
        _Jobs(),
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert "unavailable from SEC" in (job.error or "")


class _FailsAfterFirstDownload(_Acquisition):
    async def retrieve_documents(self, selections):
        (selection,) = selections
        if selection is not self.selections[0]:
            raise ValueError("SEC returned an error document")
        return [selection]


class _RecordingIngestion(_IngestRetrieved):
    def __init__(self):
        super().__init__()
        self.saved = []

    async def ingest(self, retrieved):
        self.saved.extend(selection.identity for selection in retrieved)
        return await super().ingest(retrieved)


async def test_process_saves_a_downloaded_filing_before_a_later_download_fails() -> (
    None
):
    first = _filing("10-Q", "000020", "2026-11-04")
    second = _filing("8-K", "000005", "2026-01-28")
    ingestion = _RecordingIngestion()

    job = await _process(
        _FailsAfterFirstDownload([first, second]),
        ingestion,
        _Chunker(),
        _Embedder(),
        _Jobs(),
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert ingestion.saved == [first.identity]


async def test_process_stops_downloading_once_the_latest_annual_report_is_unavailable() -> (
    None
):
    annual = _filing("10-K", "000010", "2026-02-10")
    events = [_filing("8-K", suffix, "2026-01-28") for suffix in ("000005", "000006")]
    acquisition = _PartlyUnavailableAcquisition([annual, *events], [annual])

    job = await _process(
        acquisition, _IngestRetrieved(), _Chunker(), _Embedder(), _Jobs()
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert acquisition.requested == [annual.identity]


async def test_process_stops_after_three_unavailable_filings_in_a_row() -> None:
    annual = _filing("10-K", "000010", "2026-02-10")
    events = [
        _filing("8-K", suffix, "2025-06-01")
        for suffix in ("000001", "000002", "000003", "000004")
    ]
    acquisition = _PartlyUnavailableAcquisition([annual, *events], events[:3])

    job = await _process(
        acquisition, _IngestRetrieved(), _Chunker(), _Embedder(), _Jobs()
    )

    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert "3 filings in a row" in (job.error or "")
    assert events[3].identity not in acquisition.requested
