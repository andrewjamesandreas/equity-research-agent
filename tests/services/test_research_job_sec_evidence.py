"""ResearchJob SEC readiness at the durable job and pipeline boundaries.

The default fixture retains ten champion questions and real source processing
for full-path and financial workflow consumers. Explicit scenarios start narrow
lifecycle tests at prepared scope, packet or complete-assessment publications;
all database constraints and real independent transaction boundaries remain.
"""

import asyncio
import json
import sys
import weakref
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from httpx import Request, Response
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.sec_evidence import retrieval_configuration
from app.services.research_jobs.financial_evidence import preparation
from app.services.documents.sec_edgar import embeddings as sec_embeddings
from app.external_apis.adapters import object_storage
from app.agents import model_requests
from app.services.research_jobs import pipeline
from app.services.research_jobs.question_assessment import agent as assessment_agent
from app.services.research_jobs.question_assessment import assessment_set
from app.services.research_jobs.question_assessment.assessment_set import (
    QuestionAssessmentBatchExecutionError,
    initial_configuration,
)
from app.services.research_jobs.question_assessment.citations import (
    SUPPORTED_ASSESSMENT_VERSIONS,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    SecQuestionAssessmentRunner,
)
from sec_pipeline_fixtures import (
    pipeline_configuration,
    seed_packet,
    seed_prepared_scope,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.sec_evidence import packets
from app.services.documents.sec_edgar import processing
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
    filing_selection_policy,
)
from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingMetadata,
    SECEdgarAcquisition,
    SelectedFilingDocument,
)
from app.domain.sec_filings import CreateSecFilingDocument
from app.services.documents.sec_edgar.processing import SecFilingProcessingService
from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingService
from app.services.documents.sec_edgar.embeddings import (
    DatabaseEmbeddingClaimRenewer,
    SecFilingEmbeddingService,
    SentenceTransformersEmbeddingAdapter,
)
from app.services.research_jobs.sec_evidence.retrieval import SecFilingRetrievalService
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    ChunkingPolicy,
    EmbeddingPolicy,
    RetrievalFilters,
    expected_filing_parser_version,
    resolve_embedding_policy,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    LatestFilingsPolicy,
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)
from app.services.research_jobs.sec_evidence.retrieval_scope import (
    RetrievalScopeSnapshot,
)
from database.crud.claims import ResearchJobInactiveError
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobFailureCause,
    ResearchJobWorkflowVersion,
    Status,
    UserRunQuota,
)
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.crud.documents.regulatory_filing_chunking_operations import (
    RegulatoryFilingChunkingOperationRepository,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
    SecRetrievalScope,
    SecRetrievalConfiguration as ConfigurationRow,
    SecEvidencePacket,
    SecEvidencePacketCitation,
    UnsearchableFilingCause,
)
from database.question_assessment.models import (
    QuestionAssessmentBatch,
    QuestionAssessmentSet,
    QuestionExecution,
    QuestionExecutionAttempt,
)

SEC_CONFIGURATION_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "sec_evidence"
    / "champion-v2.yaml"
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy
LEGACY_EMBEDDING_POLICY = resolve_embedding_policy(
    policy_id="sentence_transformers", version="v1"
)


async def _question_attempts(session, batch_id, question_id):
    """Read a question's retained attempts in start order, fresh from the database."""
    return list(
        await session.scalars(
            select(QuestionExecutionAttempt)
            .join(
                QuestionExecution,
                QuestionExecution.id == QuestionExecutionAttempt.execution_id,
            )
            .where(
                QuestionExecution.batch_id == batch_id,
                QuestionExecution.question_id == question_id,
            )
            .order_by(QuestionExecutionAttempt.started_at, QuestionExecutionAttempt.id)
            .execution_options(populate_existing=True)
        )
    )


async def _seed(
    factory, *, ticker="AAPL", submitted_at=None, configured=True, configuration=None
):
    user_id, job_id = uuid4(), uuid4()
    async with factory() as session:
        session.add(
            UserTable(
                id=user_id,
                username=f"sec-{user_id.hex[:12]}",
                email=f"sec-{user_id.hex[:12]}@example.com",
                hashed_password="hash",
            )
        )
        await session.flush()
        configuration_id = None
        if configured:
            registered = await SecRetrievalConfigurationRepository(session).register(
                configuration
                or load_retrieval_configuration(
                    SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
                ),
                owner_user_id=user_id if configuration is not None else None,
            )
            configuration_id = registered.id
        session.add(
            ResearchJob(
                id=job_id,
                user_id=user_id,
                ticker=ticker,
                status=Status.PENDING,
                sec_retrieval_configuration_id=configuration_id,
                **({"created_at": submitted_at} if submitted_at else {}),
            )
        )
        await session.commit()
    return job_id


def _private_configuration():
    payload = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
        mode="json"
    )
    payload.update(configuration_id="private-preparation", execution_digest="")
    payload["execution_settings"].pop("latest_filings")
    payload["execution_settings"]["chunking_policy"].update(
        policy_id="private_document", version="v1", max_tokens=300, overlap_tokens=20
    )
    payload["execution_settings"]["embedding_policy"] = (
        LEGACY_EMBEDDING_POLICY.model_dump(mode="json")
    )
    return SecRetrievalConfiguration.model_validate(payload)


@pytest.mark.parametrize("private", [False, True])
async def test_preparation_uses_pinned_policies_and_reuses_completed_job(
    get_session, monkeypatch, private
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    configuration = (
        _private_configuration()
        if private
        else load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE)
    )
    job_id = await _seed(factory, configuration=configuration if private else None)
    monkeypatch.setattr(packets, "async_session_factory", factory)

    async def run(job_id, **kwargs):
        await _finish(factory, job_id)

    worker = AsyncMock(side_effect=run)
    monkeypatch.setattr(processing, "run_sec_filing_processing_job", worker)

    await packets.prepare_sec_evidence(job_id)
    await packets.prepare_sec_evidence(job_id)

    async with factory() as session:
        research = await session.get(ResearchJob, job_id)
        assert research is not None
        job = await SecFilingProcessingJobRepository(session).get(
            research.sec_filing_processing_job_id
        )
        assert job is not None
        settings = configuration.execution_settings
        assert job.chunking_policy == settings.chunking_policy.model_dump(mode="json")
        assert job.embedding_policy == settings.embedding_policy.model_dump(mode="json")
        worker.assert_awaited_once_with(job.id, embedding_adapter=None)


def test_default_scope_acquires_two_filings_of_every_form():
    policy = packets.selection_policy_for_scope(
        LatestFilingsPolicy(per_form={"10-K": 1, "10-Q": 1, "8-K": 1})
    )

    assert policy.latest_per_form == {"10-K": 2, "10-Q": 2, "8-K": 2}


def test_scope_requesting_more_than_two_of_a_form_acquires_that_many():
    policy = packets.selection_policy_for_scope(
        LatestFilingsPolicy(per_form={"10-K": 1, "8-K": 3})
    )

    assert policy.latest_per_form == {"10-K": 2, "10-Q": 2, "8-K": 3}


def test_configuration_without_latest_filings_keeps_full_selection():
    policy = packets.selection_policy_for_scope(None)

    assert policy.latest_per_form is None


@pytest.mark.parametrize("configuration_error", ["missing", "digest", "incomplete"])
async def test_invalid_pinned_configuration_fails_before_linking_or_processing(
    get_session, monkeypatch, configuration_error
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    research_job_id = await _seed(factory, configured=False)
    if configuration_error != "missing":
        payload = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
            mode="json"
        )
        payload["configuration_id"] = f"corrupt-{uuid4().hex}"
        if configuration_error == "digest":
            payload["execution_digest"] = "0" * 64
        else:
            payload["execution_settings"]["embedding_policy"].pop("batch_size")
        async with factory() as session:
            original = await session.get(ResearchJob, research_job_id)
            assert original is not None
            row = ConfigurationRow(**payload, scope="application_default")
            session.add(row)
            await session.flush()
            research_job_id = uuid4()
            session.add(
                ResearchJob(
                    id=research_job_id,
                    user_id=original.user_id,
                    ticker="AAPL",
                    status=Status.PENDING,
                    sec_retrieval_configuration_id=row.id,
                )
            )
            await session.commit()
    monkeypatch.setattr(packets, "async_session_factory", factory)
    monkeypatch.setattr(pipeline, "async_session_factory", factory)
    worker = AsyncMock()
    monkeypatch.setattr(processing, "run_sec_filing_processing_job", worker)

    with pytest.raises(ValueError):
        await packets.prepare_sec_evidence(research_job_id)

    worker.assert_not_awaited()
    async with factory() as session:
        research = await session.get(ResearchJob, research_job_id)
        assert research is not None and research.sec_filing_processing_job_id is None
        assert research.status == Status.PENDING


async def test_pinned_preparation_materializes_and_shares_exact_representations(
    get_session, monkeypatch
):
    # Non-default private policies prove pinning; champion policies run in every
    # raw configured_pipeline test.
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    configuration = _private_configuration()
    settings = configuration.execution_settings
    job_ids = [await _seed(factory, configuration=configuration) for _ in range(2)]
    raw = ("<h1>Item 1. Business</h1><p>" + "Revenue growth. " * 450 + "</p>").encode()
    name = f"pinned-{uuid4().hex}.htm"
    request = CreateSecFilingDocument(
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name=name,
        form_type="10-K",
        filing_date=date(2025, 2, 1),
        object_key=f"sec/{name}",
        object_uri=f"s3://test/{name}",
        content_sha256=sha256(raw).hexdigest(),
        content_length=len(raw),
        content_type="text/html",
        source_url=f"https://www.sec.gov/Archives/{name}",
        downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
        submission_metadata={
            "primaryDocument": name,
            "acceptance_date_time": "2025-02-01T16:30:00Z",
        },
    )
    async with factory() as session:
        document = await SecFilingDocumentRepository(session).create_or_get(request)
        document_id = document.id
        await session.commit()
    selection = SelectedFilingDocument(
        identity=FilingDocumentIdentity(request.cik, request.accession_number, name),
        filing_metadata=FilingMetadata(
            "10-K", "2025-02-01", {"acceptance_date_time": "2025-02-01T16:30:00Z"}
        ),
    )

    class Acquisition:
        async def select(self):
            return [selection]

        async def retrieve_documents(self, selections):
            assert selections == []
            return []

    observed_embedding_policies = []

    class Adapter:
        async def embed(self, texts, *, policy):
            observed_embedding_policies.append(policy)
            return [[1.0] + [0.0] * (policy.embedding_dimension - 1) for _ in texts]

    def no_source_reads(*_args, **_kwargs):
        raise AssertionError("Preparation must not reread configuration source files")

    monkeypatch.setattr(Path, "read_text", no_source_reads)
    monkeypatch.setattr(packets, "async_session_factory", factory)
    monkeypatch.setattr(processing, "async_session_factory", factory)
    monkeypatch.setattr(
        processing,
        "object_storage_from_settings",
        lambda: SimpleNamespace(read=AsyncMock(return_value=raw)),
    )
    monkeypatch.setattr(processing, "SecEdgarHttpClient", AsyncMock)
    monkeypatch.setattr(processing, "SECEdgarAcquisition", lambda *_args: Acquisition())
    monkeypatch.setattr(processing, "SentenceTransformersEmbeddingAdapter", Adapter)

    for job_id in job_ids:
        await packets.prepare_sec_evidence(job_id)
        await packets.prepare_sec_evidence(job_id)

    assert observed_embedding_policies == [settings.embedding_policy]
    async with factory() as session:
        operations = RegulatoryFilingChunkingOperationRepository(session)
        matched = list(
            await session.scalars(
                select(RegulatoryFilingChunkingOperation).where(
                    RegulatoryFilingChunkingOperation.filing_document_id == document_id
                )
            )
        )
        assert len(matched) == 1
        chunks = await operations.get_chunk_requests(matched[0].id)
        assert len(chunks) > 1
        assert all(chunk.chunk_policy == settings.chunking_policy for chunk in chunks)
        for job_id in job_ids:
            research = await session.get(ResearchJob, job_id)
            assert research is not None
            job = await SecFilingProcessingJobRepository(session).get(
                research.sec_filing_processing_job_id
            )
            assert (
                job is not None and job.status is SecFilingProcessingJobStatus.COMPLETED
            )
            assert job.chunk_count == job.embedding_count == len(chunks)


async def _ensure(repository, research_job_id):
    ensured = await repository.ensure_for_research_job(
        research_job_id,
        filing_selection_policy=filing_selection_policy.model_dump(mode="json"),
        chunking_policy=CHUNKING_POLICY.model_dump(mode="json"),
        embedding_policy=LEGACY_EMBEDDING_POLICY.model_dump(mode="json"),
    )
    await repository.session.commit()
    return ensured


@pytest.fixture(scope="module")
def private_lifecycle_configuration():
    """Reuse one immutable historical-policy question for job lifecycle checks.

    Full public/private policy materialization remains covered above. These
    scenarios test links, state and workers rather than Question Set breadth.
    """
    historical = load_retrieval_configuration(
        SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
    )
    return pipeline_configuration(historical, questions="cited")


@pytest.mark.parametrize("mismatched_policy", ["chunking_policy", "embedding_policy"])
@pytest.mark.parametrize("completed", [False, True])
async def test_preparation_rejects_incompatible_existing_snapshots(
    get_session,
    monkeypatch,
    mismatched_policy,
    completed,
    private_lifecycle_configuration,
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    research_job_id = await _seed(
        factory, configuration=private_lifecycle_configuration
    )
    settings = private_lifecycle_configuration.execution_settings
    policies = {
        "chunking_policy": settings.chunking_policy.model_dump(mode="json"),
        "embedding_policy": settings.embedding_policy.model_dump(mode="json"),
    }
    policies[mismatched_policy]["version"] = "incompatible"
    async with factory() as session:
        job, _ = await SecFilingProcessingJobRepository(
            session
        ).ensure_for_research_job(
            research_job_id,
            filing_selection_policy=filing_selection_policy.model_dump(mode="json"),
            **policies,
        )
    if completed:
        await _finish(factory, job.id)
    monkeypatch.setattr(packets, "async_session_factory", factory)

    async def run(job_id, **kwargs):
        await _finish(factory, job_id)

    worker = AsyncMock(side_effect=run)
    monkeypatch.setattr(processing, "run_sec_filing_processing_job", worker)

    with pytest.raises(ValueError, match="policy snapshots.*pinned configuration"):
        await packets.prepare_sec_evidence(research_job_id)

    worker.assert_not_awaited()
    async with factory() as session:
        unchanged = await SecFilingProcessingJobRepository(session).get(job.id)
        assert unchanged is not None
        assert unchanged.chunking_policy == policies["chunking_policy"]
        assert unchanged.embedding_policy == policies["embedding_policy"]


async def _finish(
    factory, job_id, *, status=SecFilingProcessingJobStatus.COMPLETED, count=1
):
    async with factory() as session:
        repository = SecFilingProcessingJobRepository(session)
        job = await repository.claim_pending_job(job_id)
        assert job is not None
        job.status = status
        job.selected_document_count = count
        if status is SecFilingProcessingJobStatus.FAILED:
            job.failure_detail = "SEC unavailable"
        await session.commit()


async def test_research_job_sec_link_is_stable_and_freezes_submission_cutoff(
    get_session, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    submitted = datetime(2024, 3, 1, 12, 30, tzinfo=timezone.utc)
    first_id = await _seed(
        factory, configuration=private_lifecycle_configuration, submitted_at=submitted
    )
    second_id = await _seed(
        factory, configuration=private_lifecycle_configuration, submitted_at=submitted
    )

    async with factory() as session:
        repository = SecFilingProcessingJobRepository(session)
        first, created = await _ensure(repository, first_id)
        repeated, created_again = await _ensure(repository, first_id)
        second, second_created = await _ensure(repository, second_id)

    assert created and second_created and not created_again
    assert first.id == repeated.id != second.id
    assert datetime.fromisoformat(first.filing_selection_policy["as_of"]) == submitted
    assert second.research_job_id == second_id
    async with factory() as session:
        linked = await session.get(ResearchJob, first_id)
        assert linked is not None
        assert linked.sec_filing_processing_job_id == first.id


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_concurrent_deliveries_with_preloaded_job_reuse_one_sec_job(
    get_session, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    research_job_id = await _seed(
        factory, configuration=private_lifecycle_configuration
    )
    async with factory() as first_session, factory() as second_session:
        # Both preparations recover configuration before trying to obtain the lock.
        first_research = await first_session.get(ResearchJob, research_job_id)
        second_research = await second_session.get(ResearchJob, research_job_id)
        assert first_research is not None and second_research is not None
        assert first_research.sec_filing_processing_job_id is None
        assert second_research.sec_filing_processing_job_id is None

        results = await asyncio.gather(
            _ensure(SecFilingProcessingJobRepository(first_session), research_job_id),
            _ensure(SecFilingProcessingJobRepository(second_session), research_job_id),
        )

    assert results[0][0].id == results[1][0].id
    assert sorted(created for _, created in results) == [False, True]


async def test_submission_cutoff_excludes_filing_accepted_after_research_submission(
    get_session, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    research_job_id = await _seed(
        factory,
        configuration=private_lifecycle_configuration,
        submitted_at=datetime(2025, 2, 1, 23, 59, tzinfo=timezone.utc),
    )
    async with factory() as session:
        job, _ = await _ensure(
            SecFilingProcessingJobRepository(session), research_job_id
        )

    ticker_url = "https://www.sec.gov/files/company_tickers.json"
    submissions_url = "https://data.sec.gov/submissions/CIK0000320193.json"
    recent = {
        "accessionNumber": ["0000320193-25-000001", "0000320193-25-000002"],
        "filingDate": ["2025-02-01", "2025-02-01"],
        "reportDate": ["2024-12-31", "2024-12-31"],
        "acceptanceDateTime": ["2025-02-01T16:30:00.000Z", "2025-02-02T00:00:01.000Z"],
        "act": ["34", "34"],
        "form": ["10-K", "10-K"],
        "fileNumber": ["001-36743", "001-36743"],
        "filmNumber": ["25612345", "25612346"],
        "core_type": ["10-K", "10-K"],
        "primaryDocument": ["before.htm", "after.htm"],
        "primaryDocDescription": ["10-K", "10-K"],
        "items": ["", ""],
        "isXBRL": ["1", "1"],
        "isInlineXBRL": ["1", "1"],
    }
    client = AsyncMock()
    client.get.side_effect = [
        Response(
            200,
            json={"0": {"ticker": "AAPL", "cik_str": 320193}},
            request=Request("GET", ticker_url),
        ),
        Response(
            200,
            json={"filings": {"recent": recent}},
            request=Request("GET", submissions_url),
        ),
    ]
    selected = await SECEdgarAcquisition(
        "AAPL",
        client,
        FilingSelectionPolicy.model_validate(job.filing_selection_policy),
    ).select()

    assert [filing.identity.document_name for filing in selected] == ["before.htm"]


async def test_first_sec_job_processes_and_another_user_reuses_its_complete_evidence(
    get_session, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    first_id, second_id = (
        await _seed(factory, configuration=private_lifecycle_configuration),
        await _seed(factory, configuration=private_lifecycle_configuration),
    )
    request = CreateSecFilingDocument(
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="shared.htm",
        form_type="10-K",
        filing_date=date(2025, 2, 1),
        object_key=f"sec/{uuid4()}/shared.htm",
        object_uri="s3://test/shared.htm",
        content_sha256="a" * 64,
        content_length=10,
        content_type="text/html",
        source_url="https://www.sec.gov/Archives/shared.htm",
        downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
        submission_metadata={"primaryDocument": "shared.htm"},
    )
    selection = SelectedFilingDocument(
        identity=FilingDocumentIdentity(
            request.cik, request.accession_number, request.document_name
        ),
        filing_metadata=FilingMetadata(
            "10-K", "2025-02-01", {"acceptance_date_time": "2025-02-01T16:30:00Z"}
        ),
    )
    downloads = []

    class Acquisition:
        async def select(self):
            return [selection]

        async def retrieve_documents(self, selections):
            downloads.extend(selections)
            return [request] if selections else []

    class Ingestion:
        def __init__(self, session):
            self.repository = SecFilingDocumentRepository(session)

        async def find_existing(self, identities):
            documents = [
                await self.repository.get_by_identity(
                    identity.cik, identity.accession_number, identity.document_name
                )
                for identity in identities
            ]
            return [document for document in documents if document is not None]

        async def reuse_existing(self, documents):
            return documents

        async def ingest(self, retrieved):
            return [await self.repository.create_or_get(item) for item in retrieved]

    class Chunking:
        async def ensure_chunked(self, document_id, *, chunking_policy):
            reused = document_id in chunked_documents
            chunked_documents.add(document_id)
            return SimpleNamespace(
                document_id=document_id, reused=reused, chunks=[object()]
            )

    class Embedding:
        async def ensure_embeddings(self, chunks):
            assert len(chunks.chunks) == 1
            reused = chunks.document_id in embedded_documents
            embedded_documents.add(chunks.document_id)
            return reused

    chunked_documents, embedded_documents = set(), set()
    job_ids = []
    for research_job_id in (first_id, second_id):
        async with factory() as session:
            jobs = SecFilingProcessingJobRepository(session)
            job, _ = await _ensure(jobs, research_job_id)
            await jobs.claim_pending_job(job.id)
            await SecFilingProcessingService(
                acquisition_factory=lambda _ticker: Acquisition(),
                ingestion_service=Ingestion(session),
                chunking_service=Chunking(),
                embedding_service=Embedding(),
                job_repository=jobs,
                session=session,
                chunking_policy=ChunkingPolicy.model_validate(job.chunking_policy),
                embedding_policy=EmbeddingPolicy.model_validate(job.embedding_policy),
            ).process_claimed_job(job)
            job_ids.append(job.id)

    assert job_ids[0] != job_ids[1]
    assert downloads == [selection]
    async with factory() as session:
        saved = [
            await session.get(SecFilingProcessingJob, job_id) for job_id in job_ids
        ]
        assert [job.status for job in saved] == [
            SecFilingProcessingJobStatus.COMPLETED
        ] * 2
        # The second job reuses the first job's chunks and embeddings.
        assert [job.processed_document_count for job in saved] == [1, 0]
        rows = (
            await session.scalars(
                select(SecFilingProcessingJobDocument).where(
                    SecFilingProcessingJobDocument.processing_job_id.in_(job_ids)
                )
            )
        ).all()
        assert len(rows) == 2
        assert len({row.filing_document_id for row in rows}) == 1
        assert rows[0].filing_document_id is not None


async def test_another_research_job_cannot_adopt_a_linked_sec_job(
    get_session, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    first_id, second_id = (
        await _seed(factory, configuration=private_lifecycle_configuration),
        await _seed(factory, configuration=private_lifecycle_configuration),
    )
    async with factory() as session:
        first, _ = await _ensure(SecFilingProcessingJobRepository(session), first_id)
    async with factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                update(ResearchJob)
                .where(ResearchJob.id == second_id)
                .values(sec_filing_processing_job_id=first.id)
            )
            await session.commit()


async def test_failed_sec_job_rejects_late_completion(
    get_session, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    research_job_id = await _seed(
        factory, configuration=private_lifecycle_configuration
    )
    async with factory() as session:
        repository = SecFilingProcessingJobRepository(session)
        job, _ = await _ensure(repository, research_job_id)
        await repository.claim_pending_job(job.id)
        await repository.fail(job.id, "operator confirmed worker stopped")
        with pytest.raises(ValueError, match="terminal"):
            await repository.complete(
                job.id,
                selected_document_count=0,
                processed_document_count=0,
                chunk_count=0,
                embedding_count=0,
            )


@pytest.mark.parametrize(
    "status,count,error",
    [
        (SecFilingProcessingJobStatus.FAILED, 0, "SEC unavailable"),
        (SecFilingProcessingJobStatus.COMPLETED, 0, "Insufficient filing coverage"),
    ],
)
async def test_failed_or_empty_sec_outcome_blocks_research(
    get_session, monkeypatch, status, count, error, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind, expire_on_commit=False)
    research_job_id = await _seed(
        factory, configuration=private_lifecycle_configuration
    )
    monkeypatch.setattr(packets, "async_session_factory", factory)

    async def run(job_id, **kwargs):
        await _finish(factory, job_id, status=status, count=count)

    monkeypatch.setattr(processing, "run_sec_filing_processing_job", run)
    with pytest.raises(RuntimeError, match=error):
        await packets.prepare_sec_evidence(research_job_id)

    async with factory() as session:
        research = await session.get(ResearchJob, research_job_id)
        assert research is not None
        sec = await session.get(
            SecFilingProcessingJob, research.sec_filing_processing_job_id
        )
        assert sec is not None
        assert sec.status is status


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_duplicate_delivery_waits_for_running_job_without_second_worker(
    get_session, monkeypatch, private_lifecycle_configuration
):
    factory = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    research_job_id = await _seed(
        factory, configuration=private_lifecycle_configuration
    )
    monkeypatch.setattr(packets, "async_session_factory", factory)
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def run(job_id, **kwargs):
        nonlocal calls
        calls += 1
        async with factory() as session:
            await SecFilingProcessingJobRepository(session).claim_pending_job(job_id)
            await session.commit()
        started.set()
        await release.wait()
        async with factory() as session:
            job = await session.get(SecFilingProcessingJob, job_id)
            assert job is not None
            job.status = SecFilingProcessingJobStatus.COMPLETED
            job.selected_document_count = 1
            await session.commit()

    monkeypatch.setattr(processing, "run_sec_filing_processing_job", run)
    first = asyncio.create_task(packets.prepare_sec_evidence(research_job_id))
    await started.wait()
    second = asyncio.create_task(packets.prepare_sec_evidence(research_job_id))
    done, _ = await asyncio.wait({second}, timeout=0.5)
    assert not done and calls == 1
    release.set()
    await asyncio.gather(first, second)
    await packets.prepare_sec_evidence(research_job_id)
    assert calls == 1


@pytest.fixture
async def isolated_pipeline_sessions(get_session):
    """Use the shared isolated-schema fixture with genuinely independent sessions."""
    return async_sessionmaker(get_session.bind.engine, expire_on_commit=False)


@pytest.fixture
def pipeline_workflow_version():
    return ResearchJobWorkflowVersion.LEGACY_GRAPH_V1


@pytest.fixture
async def configured_pipeline(
    isolated_pipeline_sessions,
    pipeline_workflow_version,
    tmp_path,
    monkeypatch,
    request,
    sec_retrieval_configuration,
    question_provider_redis,
):
    """Submit a small pinned Question Set using real champion retrieval policies."""
    factory = isolated_pipeline_sessions
    scenario = getattr(request, "param", False)
    with_older = (
        scenario.get("older", False) if isinstance(scenario, dict) else scenario
    )
    form_type = (
        scenario.get("form_type", "10-K") if isinstance(scenario, dict) else "10-K"
    )
    workflow = (
        scenario.get("workflow", pipeline_workflow_version)
        if isinstance(scenario, dict)
        else pipeline_workflow_version
    )
    configuration = sec_retrieval_configuration
    if with_older == "legacy":
        configuration = load_retrieval_configuration(
            SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
        )
    elif with_older == "full":
        payload = configuration.model_dump(mode="json", exclude={"execution_digest"})
        payload["execution_settings"].pop("latest_filings")
        configuration = SecRetrievalConfiguration.model_validate(payload)
    configuration = pipeline_configuration(
        configuration,
        questions=scenario.get("questions", "cited")
        if isinstance(scenario, dict)
        else "cited",
    )
    settings = configuration.execution_settings
    question_path = tmp_path / "questions.yaml"
    question_path.write_text(
        yaml.safe_dump(settings.question_set.model_dump(mode="json"))
    )
    payload = configuration.model_dump(mode="json")
    payload["execution_settings"]["question_set"] = {"path": "questions.yaml"}
    configuration_path = tmp_path / "champion.yaml"
    configuration_path.write_text(yaml.safe_dump(payload))
    monkeypatch.setattr(
        retrieval_configuration, "CHAMPION_CONFIGURATION_PATH", configuration_path
    )

    if form_type == "10-Q":
        first_heading = "<h1>Part I</h1><h2>Item 1. Financial Statements</h2>"
        risk_heading = "<h1>Part II</h1><h2>Item 1A. Risk Factors</h2>"
    else:
        first_heading = "<h1>Item 1. Business</h1>"
        risk_heading = "<h1>Item 1A. Risk Factors</h1>"
    raw = (
        f"{first_heading}<p>"
        # Enough chunks to exceed the evidence selection K.
        + "Revenue growth products customers competition market distribution. " * 200
        + f"</p>{risk_heading}<p>"
        + "Principal risks regulation suppliers competition financial uncertainty. "
        * 20
        + "</p>"
    ).encode()
    name = f"pipeline-{uuid4().hex}.htm"
    request = CreateSecFilingDocument(
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name=name,
        form_type=form_type,
        filing_date=date(2025, 2, 1),
        object_key=f"sec/{name}",
        object_uri=f"s3://test/{name}",
        content_sha256=sha256(raw).hexdigest(),
        content_length=len(raw),
        content_type="text/html",
        source_url=f"https://www.sec.gov/Archives/{name}",
        downloaded_at=datetime(2025, 2, 1, tzinfo=timezone.utc),
        submission_metadata={
            "primaryDocument": name,
            "acceptance_date_time": "2025-02-01T16:30:00Z",
        },
    )
    async with factory() as session:
        user = UserTable(
            username=f"pipeline-{uuid4().hex[:12]}",
            email=f"pipeline-{uuid4().hex}@example.com",
            hashed_password="hash",
            is_trial=False,
        )
        session.add(user)
        document = await SecFilingDocumentRepository(session).create_or_get(request)
        document_ids = [document.id]
        older_request = None
        older_raw = (
            "<h1>Item 1. Business</h1><p>"
            + "OUTDATED revenue sources products customers. " * 300
            + "</p>"
        ).encode()
        if with_older:
            older_request = request.model_copy(
                update={
                    "accession_number": "0000320193-24-000001",
                    "document_name": f"older-{name}",
                    "object_key": f"sec/older-{name}",
                    "object_uri": f"s3://test/older-{name}",
                    "content_sha256": sha256(older_raw).hexdigest(),
                    "content_length": len(older_raw),
                    "submission_metadata": {
                        "acceptance_date_time": "2025-01-31T16:30:00Z"
                    },
                }
            )
            older_document = await SecFilingDocumentRepository(session).create_or_get(
                older_request
            )
            document_ids.append(older_document.id)
        await session.flush()
        session.add(UserRunQuota(user_id=user.id, run_limit=100))
        registered = await SecRetrievalConfigurationRepository(session).register(
            configuration, owner_user_id=None
        )
        # Insert directly: submission only creates the executable workflow.
        job = ResearchJob(
            user_id=user.id,
            ticker="AAPL",
            sec_retrieval_configuration_id=registered.id,
            required_parser_version=expected_filing_parser_version(
                settings.chunking_policy.policy_id, settings.chunking_policy.version
            ),
            workflow_version=workflow,
        )
        session.add(job)
        await session.commit()

    selection = SelectedFilingDocument(
        identity=FilingDocumentIdentity(request.cik, request.accession_number, name),
        filing_metadata=FilingMetadata(
            form_type, "2025-02-01", {"acceptance_date_time": "2025-02-01T16:30:00Z"}
        ),
    )

    class Acquisition:
        async def select(self):
            selections = [selection]
            if older_request is not None:
                selections.append(
                    SelectedFilingDocument(
                        identity=FilingDocumentIdentity(
                            older_request.cik,
                            older_request.accession_number,
                            older_request.document_name,
                        ),
                        filing_metadata=FilingMetadata(
                            "10-K",
                            "2025-01-31",
                            {"acceptance_date_time": "2025-01-31T16:30:00Z"},
                        ),
                    )
                )
            return selections

        async def retrieve_documents(self, selections):
            assert selections == []
            return []

    context = SimpleNamespace(
        factory=factory,
        form_type=form_type,
        job_id=job.id,
        user_id=user.id,
        workflow_version=workflow,
        settings=settings,
        configuration_path=configuration_path,
        question_path=question_path,
        financial_started=asyncio.Event(),
        financial_finished=asyncio.Event(),
        financial_release=asyncio.Event(),
        query_started=asyncio.Event(),
        query_release=asyncio.Event(),
        embedded=[],
        queried=[],
        query_failure=False,
        assessment_started=asyncio.Event(),
        assessment_release=asyncio.Event(),
        assessed_questions=[],
        completed_questions=set(),
        completion_changed=asyncio.Condition(),
        memo_started=asyncio.Event(),
        memo_release=asyncio.Event(),
        memo_calls=[],
        memo_failure=False,
        assessment_queue=asyncio.Queue(),
        released_question_ids=set(),
        assessment_status="insufficient_evidence",
        assessment_failure=False,
        storage=SimpleNamespace(read=AsyncMock(return_value=raw)),
        document_ids=document_ids,
        document_request=request,
    )
    context.financial_release.set()
    context.query_release.set()
    context.assessment_release.set()
    context.memo_release.set()
    if older_request is not None:
        context.storage.read.side_effect = lambda key: (
            older_raw if "older-" in key else raw
        )

    queries = {
        settings.embedding_policy.query_prefix + query.query
        for question in settings.question_set.questions
        for query in question.queries
    }

    class PreparationAdapter:
        async def embed(self, texts, *, policy):
            if texts[0] in queries:
                return await context.query_adapter.embed(texts, policy=policy)
            context.embedded.append(policy)
            if with_older:
                return [
                    ([1.0, 0.0] if "OUTDATED" in text else [0.8, 0.6])
                    + [0.0] * (policy.embedding_dimension - 2)
                    for text in texts
                ]
            return [[1.0] + [0.0] * (policy.embedding_dimension - 1) for _ in texts]

    class QueryAdapter:
        async def embed(self, texts, *, policy):
            context.queried.append((texts, policy))
            context.query_started.set()
            await context.query_release.wait()
            if context.query_failure:
                raise RuntimeError("query embedding failed")
            return [[1.0] + [0.0] * (policy.embedding_dimension - 1) for _ in texts]

    context.query_adapter = QueryAdapter()

    # One adapter serves preparation and query embedding, as in production;
    # it routes the fixed queries to the query fake.
    monkeypatch.setattr(
        sec_embeddings, "SentenceTransformersEmbeddingAdapter", PreparationAdapter
    )
    monkeypatch.setattr(pipeline, "async_session_factory", factory)
    monkeypatch.setattr(packets, "async_session_factory", factory)
    monkeypatch.setattr(processing, "async_session_factory", factory)
    monkeypatch.setattr(
        processing, "object_storage_from_settings", lambda: context.storage
    )
    monkeypatch.setattr(processing, "SecEdgarHttpClient", AsyncMock)
    monkeypatch.setattr(processing, "SECEdgarAcquisition", lambda *_args: Acquisition())
    monkeypatch.setattr(
        processing, "SentenceTransformersEmbeddingAdapter", PreparationAdapter
    )

    async def assess(messages, info):
        question_input = _assessment_input(messages)
        question_id = question_input["question"]["question_id"]
        context.assessed_questions.append(question_id)
        context.assessment_queue.put_nowait(question_id)
        context.assessment_started.set()
        if question_id not in context.released_question_ids:
            await context.assessment_release.wait()
        if context.assessment_failure:
            raise RuntimeError("assessment provider unavailable")
        proposal = _assessment_proposal(question_input, context.assessment_status)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, proposal)])

    async def write_memo(messages, info):
        payload = json.loads(
            next(
                part.content.rsplit("\n", 1)[-1]
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart)
            )
        )
        inputs = payload.get("assessment_input", payload)
        owned = inputs["context"]
        assert owned["research_job_id"] == str(context.job_id)
        assert owned["owner_user_id"] == str(context.user_id)
        assert [item["question"]["question_id"] for item in inputs["assessments"]] == [
            question.question_id for question in context.settings.question_set.questions
        ]
        set_id = UUID(inputs["assessment_set_id"])
        # Preserve the independent-transaction durability check without making
        # the fake provider rehydrate the whole packet, batch and evidence set.
        async with context.factory() as session:
            published_id = await session.scalar(
                select(QuestionAssessmentSet.id)
                .join(
                    QuestionAssessmentBatch,
                    QuestionAssessmentBatch.id == QuestionAssessmentSet.batch_id,
                )
                .join(
                    ResearchJob,
                    ResearchJob.id == QuestionAssessmentBatch.research_job_id,
                )
                .where(
                    QuestionAssessmentSet.id == set_id,
                    QuestionAssessmentSet.batch_id
                    == UUID(owned["assessment_batch_id"]),
                    QuestionAssessmentBatch.packet_id == UUID(owned["packet_id"]),
                    ResearchJob.id == context.job_id,
                    ResearchJob.user_id == context.user_id,
                )
            )
        assert published_id == set_id
        context.memo_calls.append(set_id)
        context.memo_started.set()
        await context.memo_release.wait()
        if context.memo_failure:
            raise ModelHTTPError(401, "fake-memo", "Synthetic provider rejection")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": "## Business\nSaved SEC assessment synthesis.",
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ]
        )

    monkeypatch.setattr(
        model_requests,
        "litellm_model",
        lambda *args, **kwargs: FunctionModel(write_memo),
    )
    run_question = SecQuestionAssessmentRunner.run

    async def observed_question(
        runner, research_job_id, user_id, batch_id, question_id
    ):
        result = await run_question(
            runner, research_job_id, user_id, batch_id, question_id
        )
        # Runner.run returns only after its successful publication commit.
        if research_job_id == context.job_id:
            async with context.completion_changed:
                context.completed_questions.add((batch_id, question_id))
                context.completion_changed.notify_all()
        return result

    monkeypatch.setattr(SecQuestionAssessmentRunner, "run", observed_question)
    monkeypatch.setattr(
        assessment_agent, "question_model", lambda _: FunctionModel(assess)
    )
    monkeypatch.setattr(
        object_storage, "object_storage_from_settings", lambda: context.storage
    )
    layer = scenario.get("layer", "raw") if isinstance(scenario, dict) else "raw"
    if layer != "raw":
        citations = await seed_prepared_scope(context)
        if layer != "prepared":
            context.packet = await seed_packet(context, citations)
    yield context


def _assessment_input(messages):
    return json.loads(
        next(
            part.content.split("\n", 1)[1]
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
    )["question_input"]


def _assessment_proposal(question_input, status):
    proposal = {
        "status": status,
        "answer": None,
        "assessment_rationale": "Synthetic judgment over the selected evidence.",
        "missing_information": ["Question-specific disclosure"],
        "findings": [],
        "passages": [],
        "conflicts": [],
        "limitations": ["Selected evidence only"],
    }
    if status == "insufficient_evidence":
        return proposal
    evidence = question_input["evidence"][0]
    segments = [item for item in evidence["segments"] if item["selectable"]]
    first = segments[0]
    proposal.update(
        answer=first["text"],
        missing_information=["Prior-period comparison"] if status == "partial" else [],
        findings=[
            {
                "finding_ref": "F1",
                "statement": first["text"],
                "passage_refs": ["P1"],
            }
        ],
        passages=[
            {
                "passage_ref": "P1",
                "evidence_ref": evidence["evidence_ref"],
                "span_ids": [first["span_id"]],
            }
        ],
    )
    if status == "conflicting_evidence":
        proposal["passages"].append(
            {
                "passage_ref": "P2",
                "evidence_ref": evidence["evidence_ref"],
                "span_ids": [segments[-1]["span_id"]],
            }
        )
        proposal["conflicts"] = [
            {
                "description": "Synthetic unresolved conflict.",
                "passage_refs": ["P1", "P2"],
                "resolved": False,
                "explanation": "The model judges the context insufficient.",
            }
        ]
    return proposal


async def _read_assessment_publication(context):
    """Return the job's packet, its batch's id and any published assessment set.

    The batch id is read without a lock, so this also works while a worker
    runs and after the job is terminal.
    """
    async with context.factory() as session:
        packet = await SecEvidencePacketRepository(
            session, context.factory
        ).get_for_research_job(context.job_id, context.user_id)
        assert packet is not None
        batch_id = await session.scalar(
            select(QuestionAssessmentBatch.id).where(
                QuestionAssessmentBatch.research_job_id == context.job_id,
                QuestionAssessmentBatch.packet_id == packet.id,
            )
        )
        assert batch_id is not None
        ready = await QuestionAssessmentSetRepository(
            session, QuestionAssessmentRepository(session, context.factory)
        ).get_for_research_job(
            context.job_id,
            context.user_id,
            batch_id,
            supported_versions=SUPPORTED_ASSESSMENT_VERSIONS,
        )
    return packet, batch_id, ready


async def _pin_assessment_batch(context, **limits):
    await packets.prepare_sec_evidence(context.job_id)
    packet = await packets.execute_sec_question_set(context.job_id, context.user_id)
    configuration = initial_configuration().model_dump(
        mode="json", exclude={"content_digest"}
    )
    configuration["execution_limits"].update(limits)
    async with context.factory() as session:
        batch = await QuestionAssessmentRepository(
            session, context.factory
        ).ensure_batch(
            context.job_id,
            context.user_id,
            packet.id,
            configuration=AssessmentConfiguration.model_validate(configuration),
        )
        await session.commit()
    return packet, batch


async def _wait_for_completed_questions(context, batch, count):
    async with asyncio.timeout(60):
        async with context.completion_changed:
            await context.completion_changed.wait_for(
                lambda: (
                    sum(
                        batch_id == batch.id
                        for batch_id, _ in context.completed_questions
                    )
                    == count
                )
            )
        async with context.factory() as session:
            return await QuestionAssessmentRepository(
                session, context.factory
            ).recover_batch(
                context.job_id,
                context.user_id,
                batch.id,
                supported_versions=SUPPORTED_ASSESSMENT_VERSIONS,
            )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"older": True, "questions": "cited"}], indirect=True
)
async def test_latest_packet_searches_newest_filing_and_later_filings_keep_its_scope(
    configured_pipeline,
):
    from database.crud.documents.sec_retrieval_scopes import SecRetrievalScopeRepository

    context = configured_pipeline
    await packets.prepare_sec_evidence(context.job_id)
    packet = await packets.execute_sec_question_set(context.job_id, context.user_id)
    assert packet.retrieval_scope_id is not None
    assert {outcome.search_method.value for outcome in packet.query_outcomes} == {
        "semantic",
        "keyword",
    }
    async with context.factory() as session:
        scope = await SecRetrievalScopeRepository(session).get_for_research_job(
            context.job_id, context.user_id
        )
        processing_job = await SecFilingProcessingJobRepository(session).get(
            scope.processing_job_id
        )
        # Both filings are prepared although only the newest is searchable.
        assert (
            processing_job.selected_document_count
            == processing_job.processed_document_count
            == 2
        )
        assert FilingSelectionPolicy.model_validate(
            processing_job.filing_selection_policy
        ).latest_per_form == {"10-K": 2, "10-Q": 2, "8-K": 2}
        assert (
            processing_job.chunk_count
            == processing_job.embedding_count
            > context.settings.evidence_selection.k
        )
        search = RegulatoryFilingChunkEmbeddingRepository(session)
        unrestricted = await search.similarity_search_selected(
            processing_job_id=scope.processing_job_id,
            query_embedding=[1.0]
            + [0.0] * (context.settings.embedding_policy.embedding_dimension - 1),
            chunking_policy=context.settings.chunking_policy,
            embedding_policy=context.settings.embedding_policy,
            top_k=1,
        )
        assert unrestricted[0].document_id == context.document_ids[1]
        assert (
            await search.keyword_search_selected(
                processing_job_id=scope.processing_job_id,
                query_text="revenue",
                chunking_policy=context.settings.chunking_policy,
                embedding_policy=context.settings.embedding_policy,
                document_ids=scope.snapshot.document_ids,
                top_k=1,
                filters=RetrievalFilters(accession_number="0000320193-24-000001"),
            )
            == []
        )

    assert {
        result.document_id
        for outcome in packet.query_outcomes
        for result in outcome.results
    } == {context.document_ids[0]}

    async with context.factory() as session:
        newer = context.document_request.model_copy(
            update={
                "accession_number": "0000320193-26-000001",
                "document_name": "newer-" + context.document_request.document_name,
                "object_key": "newer-" + context.document_request.object_key,
                "object_uri": context.document_request.object_uri + "-newer",
                "submission_metadata": {"acceptance_date_time": "2026-02-01T16:30:00Z"},
            }
        )
        document = await SecFilingDocumentRepository(session).create_or_get(newer)
        context.document_ids.append(document.id)
        await session.commit()
        chunks = await RegulatoryFilingChunkingService(
            context.storage,
            RegulatoryFilingChunkingOperationRepository(session),
            session=session,
        ).ensure_chunked(document.id, chunking_policy=context.settings.chunking_policy)
        await SecFilingEmbeddingService(
            RegulatoryFilingChunkEmbeddingRepository(session),
            context.settings.embedding_policy,
            context.query_adapter,
            session=session,
            claim_renewer=DatabaseEmbeddingClaimRenewer(context.factory),
        ).ensure_embeddings(chunks)
        context.configuration_path.write_text("invalid: changed champion\n")

        rankings = await SecFilingRetrievalService(
            SecFilingProcessingJobRepository(session),
            RegulatoryFilingChunkEmbeddingRepository(session),
            context.query_adapter,
        ).retrieve_question_set_for_research_job(
            context.job_id,
            context.user_id,
            context.settings,
            expected_processing_job_id=packet.processing_job_id,
        )
        assert {
            item.chunk.document_id for ranking in rankings for item in ranking.pooled
        } == {context.document_ids[0]}

    await packets.prepare_sec_evidence(context.job_id)
    assert (
        await packets.execute_sec_question_set(context.job_id, context.user_id)
        == packet
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline",
    [{"older": "legacy", "questions": "cited", "layer": "prepared"}],
    indirect=True,
)
async def test_legacy_packet_searches_full_selection_without_latest_provenance(
    configured_pipeline,
):
    from database.documents.models import RegulatoryFilingChunkEmbedding

    context = configured_pipeline
    await packets.prepare_sec_evidence(context.job_id)
    packet = await packets.execute_sec_question_set(context.job_id, context.user_id)
    assert packet.retrieval_scope_id is None
    older_citations = [
        result.chunk_id
        for outcome in packet.query_outcomes
        for result in outcome.results
        if result.document_id == context.document_ids[1]
    ]
    assert older_citations
    async with context.factory() as session:
        assert (
            await session.scalar(
                select(SecRetrievalScope.id).where(
                    SecRetrievalScope.research_job_id == context.job_id
                )
            )
            is None
        )
        await session.execute(
            delete(RegulatoryFilingChunkEmbedding).where(
                RegulatoryFilingChunkEmbedding.chunk_id == older_citations[0]
            )
        )
        await session.commit()
    assert (
        await packets.execute_sec_question_set(context.job_id, context.user_id)
        == packet
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline",
    [{"older": True, "questions": "cited", "layer": "prepared"}],
    indirect=True,
)
@pytest.mark.parametrize(
    "failure", ["missing", "corrupt", "digest", "identity", "unready"]
)
async def test_question_search_rejects_invalid_saved_scope_before_embedding(
    configured_pipeline,
    failure,
):
    context = configured_pipeline
    await packets.prepare_sec_evidence(context.job_id)
    async with context.factory() as session:
        row = await session.scalar(
            select(SecRetrievalScope).where(
                SecRetrievalScope.research_job_id == context.job_id
            )
        )
        processing_id = row.processing_job_id
        if failure == "unready":
            job = await session.get(SecFilingProcessingJob, processing_id)
            job.status = SecFilingProcessingJobStatus.RUNNING
        else:
            # Replace an unpublished pin to simulate damaged persisted state;
            # production scope updates are rejected by the immutability trigger.
            payload = {
                column.name: deepcopy(getattr(row, column.name))
                for column in SecRetrievalScope.__table__.columns
            }
            await session.delete(row)
            await session.flush()
            if failure == "corrupt":
                payload["snapshot"]["documents"] = []
            elif failure == "digest":
                payload["content_digest"] = "0" * 64
            elif failure == "identity":
                snapshot = payload["snapshot"]
                snapshot["documents"][0]["document_id"] = context.document_ids[1]
                snapshot.pop("content_digest")
                validated = RetrievalScopeSnapshot.model_validate(snapshot)
                payload["snapshot"] = validated.model_dump(mode="json")
                payload["content_digest"] = validated.content_digest
            if failure != "missing":
                session.add(SecRetrievalScope(**payload))
        await session.commit()
    async with context.factory() as session:
        service = SecFilingRetrievalService(
            SecFilingProcessingJobRepository(session),
            RegulatoryFilingChunkEmbeddingRepository(session),
            context.query_adapter,
        )
        with pytest.raises(ValueError):
            await service.retrieve_question_set_for_research_job(
                context.job_id,
                context.user_id,
                context.settings,
                expected_processing_job_id=processing_id,
            )
        assert context.queried == []


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline",
    [
        {
            "older": selection,
            "questions": "cited",
            "workflow": ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2,
        }
        for selection in (True, "full")
    ],
    ids=["latest-filings", "full-selection"],
    indirect=True,
)
async def test_incomplete_scoped_filing_fails_before_search(
    configured_pipeline, monkeypatch
):
    from database.documents.models import (
        RegulatoryFilingChunkEmbedding,
        RegulatoryFilingChunkingOperation,
        RegulatoryFilingChunks,
    )
    from app.services.research_jobs.reports import list_research_jobs

    context = configured_pipeline
    # In full-selection mode the older filing is just as necessary as the newest.
    full_selection = context.settings.latest_filings is None
    document_id = context.document_ids[1 if full_selection else 0]
    accession = "0000320193-24-000001" if full_selection else "0000320193-25-000001"
    await packets.prepare_sec_evidence(context.job_id)
    async with context.factory() as session:
        embeddings = list(
            await session.scalars(
                select(RegulatoryFilingChunkEmbedding)
                .join(
                    RegulatoryFilingChunks,
                    RegulatoryFilingChunks.chunk_id
                    == RegulatoryFilingChunkEmbedding.chunk_id,
                )
                .join(
                    RegulatoryFilingChunkingOperation,
                    RegulatoryFilingChunkingOperation.id
                    == RegulatoryFilingChunks.chunking_operation_id,
                )
                .where(
                    RegulatoryFilingChunkingOperation.filing_document_id == document_id
                )
            )
        )
        assert len(embeddings) > 1
        await session.delete(embeddings[0])
        await session.commit()

    monkeypatch.setattr(
        preparation, "prepare_financial_evidence", AsyncMock(return_value=None)
    )
    search = AsyncMock(side_effect=AssertionError("Question searches must not run"))
    monkeypatch.setattr(
        SecFilingRetrievalService, "retrieve_question_set_for_research_job", search
    )
    with pytest.raises(
        ValueError, match=f"{accession} has no complete searchable chunks"
    ):
        await pipeline.run_full_pipeline(context.job_id)
    search.assert_not_awaited()
    async with context.factory() as session:
        research = await session.get(ResearchJob, context.job_id)
        processing = await session.get(
            SecFilingProcessingJob, research.sec_filing_processing_job_id
        )
        assert processing.unsearchable_accession == accession
        assert research.status == Status.FAILED
        assert research.failure_cause == ResearchJobFailureCause.SEC_FILING_UNSEARCHABLE
        assert accession in research.failure_detail
        processing.failure_detail = "private operator diagnostic"
        await session.commit()
        user = await session.get(UserTable, context.user_id)
        (job,) = await list_research_jobs(session, user.id)
        policy = context.settings.chunking_policy
        unsearchable = (
            f"Filing preparation failed. SEC filing {accession} could not be prepared "
            f"for search under {policy.policy_id}/{policy.version}. Question searches did not run."
        )
        assert job.status == Status.FAILED
        assert job.message == unsearchable
        processing.unsearchable_cause = UnsearchableFilingCause.SEC_UNAVAILABLE
        research.failure_cause = ResearchJobFailureCause.SEC_UNAVAILABLE
        await session.commit()
        (job,) = await list_research_jobs(session, user.id)
        assert job.message == (
            f"Filing preparation failed. SEC filing {accession} could not be "
            "downloaded because SEC was temporarily unavailable. Retrying later may "
            "succeed. Question searches did not run."
        )
        assert (
            await SecFilingProcessingJobRepository(session).unsearchable_filings(
                [context.job_id], uuid4()
            )
            == {}
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline",
    [{"older": True, "questions": "cited", "layer": "prepared"}],
    indirect=True,
)
@pytest.mark.parametrize("corruption", ["scope_identity", "citation"])
async def test_latest_packet_recovery_rejects_scope_and_citation_mismatch(
    configured_pipeline, corruption
):
    from database.crud.documents.regulatory_filing_chunk_embeddings import (
        RegulatoryFilingChunkEmbeddingRepository,
    )

    context = configured_pipeline
    await packets.prepare_sec_evidence(context.job_id)
    packet = await packets.execute_sec_question_set(context.job_id, context.user_id)
    async with context.factory() as session:
        if corruption == "scope_identity":
            await session.execute(
                update(SecEvidencePacket)
                .where(SecEvidencePacket.id == packet.id)
                .values(retrieval_scope_id=None)
            )
        else:
            older = (
                await RegulatoryFilingChunkEmbeddingRepository(
                    session
                ).similarity_search_selected(
                    processing_job_id=packet.processing_job_id,
                    query_embedding=[1.0]
                    + [0.0]
                    * (context.settings.embedding_policy.embedding_dimension - 1),
                    chunking_policy=context.settings.chunking_policy,
                    embedding_policy=context.settings.embedding_policy,
                    top_k=1,
                )
            )[0]
            assert older.document_id == context.document_ids[1]
            citation = await session.scalar(
                select(SecEvidencePacketCitation).where(
                    SecEvidencePacketCitation.packet_id == packet.id
                )
            )
            citation.filing_document_id = older.document_id
            citation.chunking_operation_id = older.operation_id
            citation.chunk_id = older.chunk_id
            citation.citation_snapshot = older.model_dump(mode="json")
        await session.commit()
    async with context.factory() as session:
        with pytest.raises(ValueError, match="retrieval scope"):
            await SecEvidencePacketRepository(
                session, context.factory
            ).get_for_research_job(context.job_id, context.user_id)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("configured_pipeline", [{"questions": "mixed"}], indirect=True)
async def test_sec_preparation_publishes_pinned_evidence_and_recovers_without_yaml(
    configured_pipeline,
    monkeypatch,
):
    context = configured_pipeline
    adapters = []
    policy = context.settings.embedding_policy
    vector = [1.0] + [0.0] * (policy.embedding_dimension - 1)
    model = Mock()
    model.encode.side_effect = lambda texts, **kwargs: SimpleNamespace(
        tolist=lambda: [vector for _ in texts]
    )
    constructor = Mock(return_value=model)
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=constructor),
    )

    def new_adapter():
        adapter = SentenceTransformersEmbeddingAdapter()
        adapters.append(weakref.ref(adapter))
        return adapter

    monkeypatch.setattr(
        sec_embeddings, "SentenceTransformersEmbeddingAdapter", new_adapter
    )
    assess = assessment_set.prepare_question_assessment_set

    async def assess_after_release(**kwargs):
        assert all(reference() is None for reference in adapters)
        return await assess(**kwargs)

    monkeypatch.setattr(
        assessment_set, "prepare_question_assessment_set", assess_after_release
    )
    # Submission pinned the configuration, so later YAML edits must not apply.
    context.configuration_path.write_text("invalid: changed champion\n")
    context.question_path.write_text("questions: []\n")
    context.assessment_release.clear()
    run_context = pipeline.ResearchJobExecutionContext(
        ticker="AAPL",
        user_id=context.user_id,
    )

    task = asyncio.create_task(
        pipeline.prepare_sec_research(context.job_id, run_context)
    )
    try:
        await asyncio.wait_for(context.assessment_started.wait(), timeout=15)
        assert not task.done()
        packet, _, ready = await _read_assessment_publication(context)
        assert ready is None
        assert packet.question_set == context.settings.question_set
        query_count = sum(
            len(question.queries) for question in packet.question_set.questions
        )
        assert len(packet.query_outcomes) == 2 * query_count
        assert all(len(outcome.results) <= 5 for outcome in packet.query_outcomes)
        assert any(packet.selected_evidence.values())
        assert all(len(chunks) <= 8 for chunks in packet.selected_evidence.values())
        context.assessment_release.set()
        prepared = await task
    finally:
        context.assessment_release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert prepared.packet == packet
    # Ingestion and chunking each read a filing once; span preparation reads
    # the structure saved with each chunk instead.
    assert context.storage.read.await_count == 2 * len(context.document_ids)
    constructor.assert_called_once_with(
        policy.model,
        revision=policy.model_revision,
        truncate_dim=policy.embedding_dimension,
    )
    encoded = [text for call in model.encode.call_args_list for text in call.args[0]]
    assert any("Revenue growth" in text for text in encoded)
    assert all(
        policy.query_prefix + query.query in encoded
        for question in context.settings.question_set.questions
        for query in question.queries
    )
    assert len(prepared.assessment_set.assessments) == len(
        context.settings.question_set.questions
    )
    async with context.factory() as session:
        job = await SecFilingProcessingJobRepository(session).get(
            packet.processing_job_id
        )
        assert job.chunking_policy == context.settings.chunking_policy.model_dump(
            mode="json"
        )
        assert job.embedding_policy == policy.model_dump(mode="json")
        batch = await QuestionAssessmentRepository(
            session, context.factory
        ).ensure_batch(context.job_id, context.user_id, packet.id)
        assert batch.configuration == initial_configuration()
        assert (await _read_assessment_publication(context))[
            2
        ] == prepared.assessment_set

    context.configuration_path.unlink()
    context.question_path.unlink()
    context.storage.read.side_effect = AssertionError(
        "Completed evidence must be reused"
    )
    encode_calls = model.encode.call_count
    assessed_count = len(context.assessed_questions)

    recovered = await pipeline.prepare_sec_research(context.job_id, run_context)

    assert recovered == prepared
    assert model.encode.call_count == encode_calls
    assert len(context.assessed_questions) == assessed_count
    assert len(adapters) == 2 and all(reference() is None for reference in adapters)
    constructor.assert_called_once()
    assert context.memo_calls == []


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "mixed", "layer": "packet"}], indirect=True
)
async def test_partial_and_empty_questions_publish_owned_assessments(
    configured_pipeline,
):
    context = configured_pipeline
    context.assessment_status = "partial"
    await pipeline.prepare_sec_research(
        context.job_id,
        pipeline.ResearchJobExecutionContext(
            ticker="AAPL",
            user_id=context.user_id,
        ),
    )
    packet, batch_id, ready = await _read_assessment_publication(context)
    assert ready is not None
    assert {assessment.status for assessment in ready.assessments} == {
        "partial",
        "insufficient_evidence",
    }
    empty_ids = {
        question_id
        for question_id, evidence in packet.selected_evidence.items()
        if not evidence
    }
    assert empty_ids
    assert set(context.assessed_questions) == set(packet.selected_evidence) - empty_ids
    passage = next(p for assessment in ready.assessments for p in assessment.passages)
    async with context.factory() as session:
        repository = QuestionAssessmentRepository(session, context.factory)
        for question_id in empty_ids:
            completed = await repository.get_assessment(
                context.job_id, context.user_id, batch_id, question_id
            )
            assert completed is not None
            assert completed.result.status == "insufficient_evidence"
            assert completed.execution.origin == "deterministic_empty_evidence"
            assert completed.execution.model_call is None
        owned = QuestionAssessmentSetRepository(
            session, QuestionAssessmentRepository(session, context.factory)
        )
        assert (
            await owned.get_cited_passage(
                context.job_id,
                context.user_id,
                batch_id,
                passage.passage_id,
                supported_versions=SUPPORTED_ASSESSMENT_VERSIONS,
            )
            == passage
        )
    assert ready.context.packet_id == packet.id


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "budget", "layer": "packet"}], indirect=True
)
async def test_pinned_batch_budget_failure_prevents_publication(configured_pipeline):
    context = configured_pipeline
    packet, batch = await _pin_assessment_batch(
        context, max_concurrency=1, max_batch_requests=1
    )
    with pytest.raises(QuestionAssessmentBatchExecutionError) as error:
        await pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        )
    assert error.value.failure_type == "budget_exhausted"
    assert len(context.assessed_questions) == 1
    assert (await _read_assessment_publication(context))[2] is None
    async with context.factory() as session:
        repository = QuestionAssessmentRepository(session, context.factory)
        completed = await repository.get_assessment(
            context.job_id, context.user_id, batch.id, context.assessed_questions[0]
        )
        assert completed is not None
        research = await session.get(ResearchJob, packet.research_job_id)
        assert research.status == Status.PENDING
        assert research.graph_started_at is None


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "recovery", "layer": "packet"}], indirect=True
)
async def test_pending_job_recovers_partial_assessments_after_cancellation(
    configured_pipeline, monkeypatch
):
    context = configured_pipeline
    packet, batch = await _pin_assessment_batch(context, max_concurrency=1)
    nonempty_ids = [
        qid for qid, evidence in packet.selected_evidence.items() if evidence
    ]
    context.released_question_ids.add(nonempty_ids[0])
    context.assessment_release.clear()
    task = asyncio.create_task(
        pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        )
    )
    try:
        assert (
            await asyncio.wait_for(context.assessment_queue.get(), timeout=15)
            == nonempty_ids[0]
        )
        assert (
            await asyncio.wait_for(context.assessment_queue.get(), timeout=15)
            == nonempty_ids[1]
        )
        async with context.factory() as session:
            original = await QuestionAssessmentRepository(
                session, context.factory
            ).get_assessment(context.job_id, context.user_id, batch.id, nonempty_ids[0])
            assert original is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        context.assessment_release.set()

    def changed_defaults():
        raise AssertionError("Recovery must not consult changed assessment defaults")

    monkeypatch.setattr(assessment_set, "initial_configuration", changed_defaults)
    context.configuration_path.unlink()
    context.question_path.unlink()
    await pipeline.prepare_sec_research(
        context.job_id,
        pipeline.ResearchJobExecutionContext(
            ticker="AAPL",
            user_id=context.user_id,
        ),
    )
    recovered_packet, recovered_batch_id, ready = await _read_assessment_publication(
        context
    )
    assert recovered_packet.id == packet.id
    assert recovered_batch_id == batch.id
    assert ready is not None
    assert context.assessed_questions.count(nonempty_ids[0]) == 1
    assert (
        next(
            a for a in ready.assessments if a.question.question_id == nonempty_ids[0]
        ).assessment_id
        == original.id
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "mixed", "layer": "packet"}], indirect=True
)
async def test_redeliveries_wait_for_live_claim_and_share_publication(
    configured_pipeline, monkeypatch
):
    context = configured_pipeline
    packet, batch = await _pin_assessment_batch(context)
    empty_id = next(
        qid for qid, evidence in packet.selected_evidence.items() if not evidence
    )
    async with context.factory() as session:
        claim = await QuestionAssessmentRepository(
            session, context.factory
        ).claim_question(context.job_id, context.user_id, batch.id, empty_id)
        assert claim is not None
        await session.commit()
    # Reconstruct each complete assessment set once per read transaction.
    # Repeated reconstruction can queue concurrent redeliveries on job locks.
    evidence_reads = {}
    read_set = QuestionAssessmentSetRepository.get_for_research_job

    async def count_evidence_reads(repository, *args, **kwargs):
        result = await read_set(repository, *args, **kwargs)
        transaction = repository.session.sync_session.get_transaction()
        evidence_reads[transaction] = evidence_reads.get(transaction, 0) + 1
        assert evidence_reads[transaction] == 1, (
            "A transaction reconstructed the same complete assessment evidence repeatedly"
        )
        return result

    monkeypatch.setattr(
        QuestionAssessmentSetRepository,
        "get_for_research_job",
        count_evidence_reads,
    )
    claim_released = asyncio.Event()
    both_deliveries_waiting = asyncio.Event()
    waiting_deliveries = 0

    async def wait_for_claim_release():
        nonlocal waiting_deliveries
        waiting_deliveries += 1
        if waiting_deliveries == 2:
            both_deliveries_waiting.set()
        await claim_released.wait()

    # Control only the preparation wait boundary; never patch global asyncio.
    monkeypatch.setattr(
        assessment_set, "wait_for_unfinished_set", wait_for_claim_release
    )
    tasks = [
        asyncio.create_task(
            pipeline.prepare_sec_research(
                context.job_id,
                pipeline.ResearchJobExecutionContext(
                    ticker="AAPL",
                    user_id=context.user_id,
                ),
            )
        )
        for _ in range(2)
    ]
    try:
        recovered = await _wait_for_completed_questions(
            context, batch, len(packet.question_set.questions) - 1
        )
        assert recovered.blocked_question_ids == (empty_id,)
        await asyncio.wait_for(both_deliveries_waiting.wait(), timeout=15)
        assert all(not task.done() for task in tasks)
        assert (await _read_assessment_publication(context))[2] is None
        async with context.factory() as session:
            completed = await QuestionAssessmentRepository(
                session, context.factory
            ).complete_empty_question(
                context.job_id,
                context.user_id,
                batch.id,
                empty_id,
                claim_token=claim.token,
            )
            await session.commit()
        claim_released.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert len(context.assessed_questions) == len(set(context.assessed_questions))
    _, _, ready = await _read_assessment_publication(context)
    assert ready is not None
    assert completed.id in {a.assessment_id for a in ready.assessments}
    assert context.memo_calls == []


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "cited", "layer": "packet"}], indirect=True
)
@pytest.mark.parametrize("late_result", ["response", "provider_failure", "cancelled"])
async def test_stale_preparation_cannot_replace_recovered_assessments(
    configured_pipeline, late_result, monkeypatch
):
    context = configured_pipeline
    packet, batch = await _pin_assessment_batch(
        context, max_concurrency=1, timeout_seconds=300
    )
    question_id = next(
        qid for qid, evidence in packet.selected_evidence.items() if evidence
    )
    old_started, release_old = asyncio.Event(), asyncio.Event()
    calls = []

    async def respond(messages, info):
        question_input = _assessment_input(messages)
        qid = question_input["question"]["question_id"]
        calls.append(qid)
        if qid == question_id and calls.count(qid) == 1:
            old_started.set()
            await release_old.wait()
            if late_result == "provider_failure":
                raise RuntimeError("superseded provider call failed")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    _assessment_proposal(question_input, "insufficient_evidence"),
                )
            ]
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            assessment_agent, "question_model", lambda _: FunctionModel(respond)
        )
        old = asyncio.create_task(
            pipeline.prepare_sec_research(
                context.job_id,
                pipeline.ResearchJobExecutionContext(
                    ticker="AAPL",
                    user_id=context.user_id,
                ),
            )
        )
        try:
            await asyncio.wait_for(old_started.wait(), timeout=30)
            async with context.factory() as session:
                attempts = await _question_attempts(session, batch.id, question_id)
                expired = datetime.now(timezone.utc) - timedelta(seconds=1)
                await session.execute(
                    update(QuestionExecution)
                    .where(
                        QuestionExecution.batch_id == batch.id,
                        QuestionExecution.question_id == question_id,
                    )
                    .values(
                        claim_expires_at=expired,
                        started_at=expired - timedelta(seconds=300),
                    )
                )
                await session.execute(
                    update(QuestionExecutionAttempt)
                    .where(QuestionExecutionAttempt.id == attempts[0].id)
                    .values(
                        expires_at=expired, started_at=expired - timedelta(seconds=300)
                    )
                )
                await session.commit()
            await asyncio.wait_for(
                pipeline.prepare_sec_research(
                    context.job_id,
                    pipeline.ResearchJobExecutionContext(
                        ticker="AAPL",
                        user_id=context.user_id,
                    ),
                ),
                timeout=60,
            )
            _, _, ready = await _read_assessment_publication(context)
            assert ready is not None
            if late_result == "cancelled":
                old.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(old, timeout=60)
            else:
                release_old.set()
                await asyncio.wait_for(old, timeout=60)
        finally:
            release_old.set()
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
    assert (await _read_assessment_publication(context))[2] == ready
    assert calls.count(question_id) == 2
    async with context.factory() as session:
        research = await session.get(ResearchJob, context.job_id)
        assert research.status == Status.PENDING
        attempts = await _question_attempts(session, batch.id, question_id)
        assert [attempt.status for attempt in attempts] == ["expired", "completed"]


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "cited", "layer": "packet"}], indirect=True
)
async def test_terminal_transition_during_assessment_stops_without_publication(
    configured_pipeline,
):
    # Every terminal status takes the same inactive-job path.
    status = Status.FAILED
    context = configured_pipeline
    context.assessment_release.clear()
    task = asyncio.create_task(
        pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        )
    )
    try:
        await asyncio.wait_for(context.assessment_started.wait(), timeout=15)
        async with context.factory() as session, session.begin():
            research = await session.get(ResearchJob, context.job_id)
            research.status = status
        context.assessment_release.set()
        with pytest.raises(ResearchJobInactiveError):
            await asyncio.wait_for(task, timeout=30)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        context.assessment_release.set()
    assert (await _read_assessment_publication(context))[2] is None
    async with context.factory() as session:
        research = await session.get(ResearchJob, context.job_id)
        assert research.status == status
        assert research.graph_started_at is None
    assert context.memo_calls == []


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
@pytest.mark.parametrize("stage", ["preparation", "query"])
async def test_sec_preparation_failure_prevents_packet(configured_pipeline, stage):
    context = configured_pipeline
    if stage == "preparation":
        context.storage.read.side_effect = RuntimeError("source storage unavailable")
    else:
        context.query_failure = True

    with pytest.raises(
        RuntimeError, match="source storage unavailable|query embedding failed"
    ):
        await pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        )

    async with context.factory() as session:
        research = await session.get(ResearchJob, context.job_id)
        assert research.status == Status.PENDING
        assert research.graph_started_at is None
        assert (
            await SecEvidencePacketRepository(
                session, context.factory
            ).get_for_research_job(context.job_id, context.user_id)
            is None
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "cited", "layer": "packet"}], indirect=True
)
@pytest.mark.parametrize(
    ("packet_changes", "error"),
    [
        ({"evidence_selection": None}, "no pinned evidence selection"),
        ({"retrieval_policy_version": "unsupported"}, "not produced by the RRF"),
    ],
)
async def test_sec_selection_failure_prevents_assessment_publication(
    configured_pipeline, monkeypatch, packet_changes, error
):
    context = configured_pipeline

    execute = packets.execute_sec_question_set

    async def invalid_packet(research_job_id, user_id, **kwargs):
        packet = await execute(research_job_id, user_id, **kwargs)
        return replace(packet, **packet_changes)

    monkeypatch.setattr(packets, "execute_sec_question_set", invalid_packet)

    with pytest.raises(ValueError, match=error):
        await pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        )

    async with context.factory() as session:
        research = await session.get(ResearchJob, context.job_id)
        assert research.status == Status.PENDING
        assert research.graph_started_at is None
        # Publication alone is insufficient: selection must also validate.
        assert (
            await SecEvidencePacketRepository(
                session, context.factory
            ).get_for_research_job(context.job_id, context.user_id)
            is not None
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "mixed", "layer": "prepared"}], indirect=True
)
async def test_concurrent_sec_deliveries_publish_one_packet_and_assessment_set(
    configured_pipeline, monkeypatch
):
    context = configured_pipeline
    query_barrier = asyncio.Barrier(2)
    embed_query = context.query_adapter.embed

    async def concurrent_queries(texts, *, policy):
        # Both deliveries must enter actual retrieval before either can publish.
        await asyncio.wait_for(query_barrier.wait(), timeout=15)
        return await embed_query(texts, policy=policy)

    monkeypatch.setattr(context.query_adapter, "embed", concurrent_queries)

    await asyncio.gather(
        pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        ),
        pipeline.prepare_sec_research(
            context.job_id,
            pipeline.ResearchJobExecutionContext(
                ticker="AAPL",
                user_id=context.user_id,
            ),
        ),
    )

    assert context.memo_calls == []
    assert len(context.queried) == 2 * sum(
        len(question.queries) for question in context.settings.question_set.questions
    )
    async with context.factory() as session:
        packet = await SecEvidencePacketRepository(
            session, context.factory
        ).get_for_research_job(context.job_id, context.user_id)
        assert packet is not None
        assert any(packet.selected_evidence.values())
        publications = await session.scalars(
            select(SecEvidencePacket).where(
                SecEvidencePacket.research_job_id == context.job_id
            )
        )
        assert len(publications.all()) == 1
        assessment_sets = await session.scalars(
            select(QuestionAssessmentSet)
            .join(
                QuestionAssessmentBatch,
                QuestionAssessmentBatch.id == QuestionAssessmentSet.batch_id,
            )
            .where(QuestionAssessmentBatch.research_job_id == context.job_id)
        )
        assert len(assessment_sets.all()) == 1
