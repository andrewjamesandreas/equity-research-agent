"""Published SEC evidence packets are complete, scoped, and recoverable."""

import uuid
import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic_core import PydanticSerializationError
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    FilingSection,
    RetrievedChunk,
    resolve_embedding_policy,
)
from app.services.research_jobs.sec_evidence.retrieval import SecFilingRetrievalService
from claim_helpers import complete_embeddings
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)
from database.crud.documents.sec_retrieval_configurations import (
    RegisteredSecRetrievalConfiguration,
    SecRetrievalConfigurationRepository,
)
from database.crud.documents.sec_retrieval_scopes import SecRetrievalScopeRepository
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.packets import SecQuestionSetExecutor
from app.services.research_jobs.sec_evidence.retrieval import (
    EvidenceQueryOutcome,
    pool_question,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SearchMethod,
    SecEvidenceRetrievalPolicy,
)
from database.accounts.models import UserTable
from database.research_jobs.models import ResearchJob
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.documents.models import (
    Document,
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkEmbedding,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecEvidencePacket,
    SecEvidencePacketCitation,
    SecEvidencePacketQuery,
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
    SecRetrievalConfiguration as ConfigurationRow,
    SecRetrievalScope,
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


def packet_repository(session: AsyncSession) -> SecEvidencePacketRepository:
    """Use fresh publication sessions on the test session's database bind."""
    assert session.bind is not None
    return SecEvidencePacketRepository(
        session,
        async_sessionmaker(
            bind=session.bind,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        ),
    )


def question_set() -> QuestionSet:
    return QuestionSet.model_validate(
        {
            "set_id": "sec-test",
            "version": "v1",
            "questions": [
                {
                    "question_id": "revenue",
                    "category": "business",
                    "research_question": "Where does revenue come from?",
                    "queries": [
                        {
                            "question_id": "revenue",
                            "query_id": "revenue-query",
                            "query": "revenue sources",
                            "result_limit": 3,
                            "filters": {"form_type": "10-K"},
                        }
                    ],
                }
            ],
        }
    )


async def completed_job(session: AsyncSession, research_job_id: uuid.UUID) -> uuid.UUID:
    job = SecFilingProcessingJob(
        ticker="AAPL",
        filing_selection_policy={},
        chunking_policy={},
        embedding_policy={},
        research_job_id=research_job_id,
        status=SecFilingProcessingJobStatus.COMPLETED,
    )
    session.add(job)
    await session.flush()
    research_job = await session.get(ResearchJob, research_job_id)
    assert research_job is not None
    research_job.sec_filing_processing_job_id = job.id
    await session.flush()
    return job.id


async def configured_job(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    questions: QuestionSet | None = None,
    hybrid: bool = False,
    status: str = "pending",
) -> tuple[ResearchJob, uuid.UUID, RegisteredSecRetrievalConfiguration]:
    """Pin a private configuration to a new job with a completed matching SEC job.

    The pin uses the legacy policies that ``selected_chunk`` prepares by default,
    the given Question Set, semantic or hybrid search, and RRF K=60.
    """
    payload = load_retrieval_configuration(
        SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
    ).model_dump(mode="json", exclude={"execution_digest"})
    payload["version"] = f"test-{uuid.uuid4().hex}"
    payload["execution_settings"].update(
        question_set=(questions or question_set()).model_dump(mode="json"),
        chunking_policy=CHUNKING_POLICY.model_dump(mode="json"),
        embedding_policy=LEGACY_EMBEDDING_POLICY.model_dump(mode="json"),
    )
    payload["execution_settings"]["keyword_policy"]["enabled"] = hybrid
    record = await SecRetrievalConfigurationRepository(session).register(
        SecRetrievalConfiguration.model_validate(payload), owner_user_id=user_id
    )
    job = ResearchJob(
        user_id=user_id,
        ticker="AAPL",
        status=status,
        sec_retrieval_configuration_id=record.id,
    )
    session.add(job)
    await session.flush()
    processing_id = await completed_job(session, job.id)
    processing = await session.get(SecFilingProcessingJob, processing_id)
    assert processing is not None
    processing.chunking_policy = CHUNKING_POLICY.model_dump(mode="json")
    processing.embedding_policy = LEGACY_EMBEDDING_POLICY.model_dump(mode="json")
    await session.flush()
    return job, processing_id, record


async def delete_user_with_configurations(
    session_factory: async_sessionmaker[AsyncSession], user_id: uuid.UUID
) -> None:
    """Remove a committed test user after the jobs that pin its configurations."""
    async with session_factory() as session:
        await session.execute(delete(ResearchJob).where(ResearchJob.user_id == user_id))
        await session.execute(
            delete(ConfigurationRow).where(ConfigurationRow.owner_user_id == user_id)
        )
        await session.execute(delete(UserTable).where(UserTable.id == user_id))
        await session.commit()


async def selected_chunk(
    session: AsyncSession,
    processing_job_id: uuid.UUID,
    *,
    chunk_id: str | None = None,
    document_name="filing.htm",
    chunking_policy=CHUNKING_POLICY,
    embedding_policy=LEGACY_EMBEDDING_POLICY,
    submission_metadata=None,
    form_type="10-K",
) -> RetrievedChunk:
    now = datetime.now(timezone.utc)
    document = SecFilingDocument(
        object_key=f"evidence/{uuid.uuid4()}",
        object_uri="s3://evidence/filing.htm",
        content_sha256="a" * 64,
        content_length=100,
        content_type="text/html",
        source_url="https://www.sec.gov/Archives/filing.htm",
        downloaded_at=now,
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name=document_name,
        form_type=form_type,
        filing_date=date(2025, 2, 1),
        submission_metadata=submission_metadata or {},
    )
    session.add(document)
    await session.flush()
    session.add(
        SecFilingProcessingJobDocument(
            processing_job_id=processing_job_id,
            filing_document_id=document.id,
            cik=document.cik,
            accession_number=document.accession_number,
            document_name=document.document_name,
        )
    )
    operation = RegulatoryFilingChunkingOperation(
        filing_document_id=document.id,
        chunker_policy_id=chunking_policy.policy_id,
        chunker_policy_version=chunking_policy.version,
        chunker_strategy=chunking_policy.strategy,
        chunker_tokenizer=chunking_policy.tokenizer,
        chunker_max_tokens=chunking_policy.max_tokens,
        chunker_overlap_tokens=chunking_policy.overlap_tokens,
        status=RegulatoryFilingChunkingOperationStatus.PENDING,
        attempt_count=0,
    )
    session.add(operation)
    await session.flush()
    chunk_id = chunk_id or f"chunk-{uuid.uuid4()}"
    session.add(
        RegulatoryFilingChunks(
            chunk_id=chunk_id,
            chunking_operation_id=operation.id,
            filing_section="business",
            section_path="item_1",
            start_offset=0,
            end_offset=15,
            chunk_index=0,
            chunk_content="Revenue grew 20%",
            chunk_metadata={},
            chunker_policy_id=chunking_policy.policy_id,
            chunker_policy_version=chunking_policy.version,
        )
    )
    await session.flush()
    # Publish the complete chunk set, as the publication guard requires.
    operation.status = RegulatoryFilingChunkingOperationStatus.COMPLETED
    operation.attempt_count = operation.parser_attempt = 1
    operation.claimed_at = operation.started_at = now
    operation.finished_at = now
    operation.chunk_count = 1
    operation.parser_version = CURRENT_SEC_PARSER_RELEASE.parser_id
    await session.flush()
    return RetrievedChunk(
        chunk_id=chunk_id,
        content="Revenue grew 20%",
        score=0.94,
        document_id=document.id,
        filing_section=FilingSection.BUSINESS,
        section_heading="Business",
        source_anchor="item-1",
        source_url=document.source_url,
        cik=document.cik,
        accession_number=document.accession_number,
        document_name=document.document_name,
        form_type=document.form_type,
        filing_date=document.filing_date,
        operation_id=operation.id,
        document_sha256=document.content_sha256,
        chunking_policy_id=chunking_policy.policy_id,
        chunking_policy_version=chunking_policy.version,
        embedding_policy_id=embedding_policy.policy_id,
        embedding_policy_version=embedding_policy.version,
        embedding_model=embedding_policy.model,
        embedding_model_revision=embedding_policy.model_revision,
        section_path="item_1",
        start_offset=0,
        end_offset=15,
        chunk_index=0,
    )


@pytest.mark.parametrize(
    "counts, form, expected_indices",
    [
        ({"10-K": 1, "10-Q": 1, "8-K": 1}, "10-K", [2]),
        ({"10-K": 5}, "10-K", [2, 1, 0]),
        ({"8-K": 2, "10-Q": 4}, "8-K", [2, 1]),
    ],
)
async def test_latest_scope_pins_same_day_cutoff_and_canonical_ties(
    get_session, valid_research_job_id, counts, form, expected_indices
):
    session = get_session
    job = await session.get(ResearchJob, valid_research_job_id)
    job.created_at = datetime(2025, 2, 1, 12, tzinfo=timezone.utc)
    payload = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"]["question_set"] = question_set().model_dump(
        mode="json"
    )
    payload["execution_settings"]["latest_filings"]["per_form"] = counts
    registered = await SecRetrievalConfigurationRepository(session).register(
        SecRetrievalConfiguration.model_validate(payload), owner_user_id=job.user_id
    )
    # Configuration pins are immutable even on legacy jobs: create a new configured job.
    research = ResearchJob(
        user_id=job.user_id,
        ticker="AAPL",
        created_at=job.created_at,
        sec_retrieval_configuration_id=registered.id,
    )
    session.add(research)
    await session.flush()
    processing_id = await completed_job(session, research.id)
    processing_job = await session.get(SecFilingProcessingJob, processing_id)
    settings = registered.configuration.execution_settings
    processing_job.chunking_policy = settings.chunking_policy.model_dump(mode="json")
    processing_job.embedding_policy = settings.embedding_policy.model_dump(mode="json")
    results = []
    for name, acceptance in [
        ("old.htm", "2025-01-31T12:00:00Z"),
        ("b.htm", "2025-02-01T12:00:00Z"),
        ("a.htm", "2025-02-01T13:00:00+01:00"),
        ("future.htm", "2025-02-01T12:00:01Z"),
    ]:
        results.append(
            await selected_chunk(
                session,
                processing_id,
                document_name=name,
                form_type=form,
                submission_metadata={"acceptance_date_time": acceptance},
                chunking_policy=settings.chunking_policy,
                embedding_policy=settings.embedding_policy,
            )
        )
    processing_job.selected_document_count = len(results)
    await session.flush()
    repository = SecRetrievalScopeRepository(session)
    scope = await repository.ensure_for_research_job(research.id, job.user_id)
    assert scope.snapshot.document_ids == tuple(
        results[index].document_id for index in expected_indices
    )
    assert scope.snapshot.cutoff == research.created_at
    assert await repository.ensure_for_research_job(research.id, job.user_id) == scope
    with pytest.raises(IntegrityError, match="retrieval scopes are immutable"):
        async with session.begin_nested():
            await session.execute(
                update(SecRetrievalScope)
                .where(SecRetrievalScope.research_job_id == research.id)
                .values(snapshot={})
            )
    with pytest.raises(PermissionError):
        await repository.get_for_research_job(research.id, uuid.uuid4())
    outcomes = tuple(
        EvidenceQueryOutcome("revenue-query", (results[3],), method)
        for method in settings.packet_policy.search_methods
    )
    with pytest.raises(ValueError, match="retrieval scope"):
        await packet_repository(session).publish(
            research.id,
            job.user_id,
            outcomes,
            configuration=registered,
        )
    renamed = await session.get(
        SecFilingDocument, results[expected_indices[0]].document_id
    )
    renamed.document_name = "renamed.htm"
    await session.flush()
    with pytest.raises(ValueError, match="identities differ from Selected Filing Set"):
        await repository.get_for_research_job(research.id, job.user_id)


@pytest.mark.parametrize(
    "form_type, metadata, counts, error",
    [
        ("10-K", {"acceptanceDateTime": None}, {"10-K": 1}, "acceptance timestamp"),
        (
            "10-K",
            {"acceptanceDateTime": "garbage"},
            {"10-K": 1},
            "acceptance timestamp",
        ),
        (
            "10-K",
            {"acceptanceDateTime": "2025-02-01"},
            {"10-K": 1},
            "acceptance timestamp",
        ),
        (
            "10-K",
            {"acceptanceDateTime": "2025-02-01T12:00:01Z"},
            {"10-K": 1},
            "retrieval scope is empty",
        ),
        (
            "10-K",
            {"acceptanceDateTime": "2025-02-01T12:00:00Z"},
            {"8-K": 1},
            "retrieval scope is empty",
        ),
        ("10-K", ["not-a-dict"], {"10-K": 1}, "Invalid SEC acceptance metadata"),
        ("DEF 14A", ["not-a-dict"], {"10-K": 1}, "retrieval scope is empty"),
    ],
)
async def test_invalid_or_empty_latest_scope_is_not_published(
    get_session, valid_research_job_id, form_type, metadata, counts, error
):
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    payload = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"]["latest_filings"]["per_form"] = counts
    registered = await SecRetrievalConfigurationRepository(get_session).register(
        SecRetrievalConfiguration.model_validate(payload), owner_user_id=owner.user_id
    )
    job = ResearchJob(
        user_id=owner.user_id,
        ticker="AAPL",
        created_at=datetime(2025, 2, 1, 12, tzinfo=timezone.utc),
        sec_retrieval_configuration_id=registered.id,
    )
    get_session.add(job)
    await get_session.flush()
    processing_id = await completed_job(get_session, job.id)
    processing_job = await get_session.get(SecFilingProcessingJob, processing_id)
    settings = registered.configuration.execution_settings
    processing_job.chunking_policy = settings.chunking_policy.model_dump(mode="json")
    processing_job.embedding_policy = settings.embedding_policy.model_dump(mode="json")
    processing_job.selected_document_count = 1
    await selected_chunk(
        get_session,
        processing_id,
        submission_metadata=metadata,
        form_type=form_type,
        chunking_policy=settings.chunking_policy,
        embedding_policy=settings.embedding_policy,
    )
    repository = SecRetrievalScopeRepository(get_session)
    with pytest.raises(ValueError, match=error):
        await repository.ensure_for_research_job(job.id, owner.user_id)
    with pytest.raises(ValueError, match="scope is missing"):
        await repository.get_for_research_job(job.id, owner.user_id)


async def test_empty_success_round_trips_and_reuses_completed_packet(
    get_session: AsyncSession, valid_research_job_id: uuid.UUID
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, _, record = await configured_job(get_session, owner.user_id)
    repository = packet_repository(get_session)
    question = question_set()
    outcomes = (EvidenceQueryOutcome(query_id="revenue-query", results=()),)

    first = await repository.publish(
        job.id, owner.user_id, outcomes, configuration=record
    )
    second = await repository.publish(
        job.id, owner.user_id, outcomes, configuration=record
    )
    recovered = await repository.get_for_research_job(job.id, owner.user_id)

    assert first == second == recovered
    assert recovered is not None
    assert recovered.question_set == question
    assert recovered.query_outcomes == outcomes
    assert recovered.query_outcomes[0].search_method == "semantic"
    assert recovered.question_rankings[0].queries[0].search_method == "semantic"


@pytest.mark.parametrize("invalid", ["missing", "reversed"])
async def test_hybrid_publication_requires_all_ordered_method_outcomes_atomically(
    get_session,
    valid_research_job_id,
    invalid,
):
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    job, _, record = await configured_job(get_session, owner.user_id, hybrid=True)
    repository = packet_repository(get_session)
    semantic = EvidenceQueryOutcome("revenue-query", ())
    keyword = EvidenceQueryOutcome("revenue-query", (), SearchMethod.KEYWORD)
    outcomes = {"missing": (semantic,), "reversed": (keyword, semantic)}[invalid]
    with pytest.raises(ValueError):
        await repository.publish(job.id, owner.user_id, outcomes, configuration=record)
    assert await repository.get_for_research_job(job.id, owner.user_id) is None
    empty = (semantic, keyword)
    first = await repository.publish(job.id, owner.user_id, empty, configuration=record)
    assert first.question_rankings[0].pooled == ()
    assert (
        await repository.publish(job.id, owner.user_id, empty, configuration=record)
        == first
    )


async def test_hybrid_executor_retries_failed_keyword_search_then_recovers_and_reuses_packet(
    get_session,
    valid_research_job_id,
    other_research_job_id,
):
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    stranger = await get_session.get(ResearchJob, other_research_job_id)
    embedding_policy = LEGACY_EMBEDDING_POLICY.model_copy(
        update={"version": "fixture", "embedding_dimension": 3}
    )
    payload = question_set().model_dump(mode="json", exclude={"content_digest"})
    queries = payload["questions"][0]["queries"]
    queries[0]["keyword_query"] = "revenue"
    queries.append(
        {
            "question_id": "revenue",
            "query_id": "empty-query",
            "query": "unfindable",
            "result_limit": 1,
            "filters": {"form_type": "10-Q"},
        }
    )
    questions = QuestionSet.model_validate(payload)
    configuration_payload = load_retrieval_configuration(
        Path("tests/fixtures/sec_evidence/champion-v1.yaml")
    ).model_dump(mode="json", exclude={"execution_digest"})
    configuration_payload["execution_settings"].update(
        question_set=questions.model_dump(mode="json"),
        chunking_policy=CHUNKING_POLICY.model_dump(mode="json"),
        embedding_policy=embedding_policy.model_dump(mode="json"),
        retrieval_policy={"policy_id": "rrf", "version": "v1", "rrf_k": 1},
    )
    configuration = await SecRetrievalConfigurationRepository(get_session).register(
        SecRetrievalConfiguration.model_validate(configuration_payload),
        owner_user_id=owner.user_id,
    )
    configured_owner = ResearchJob(
        user_id=owner.user_id,
        ticker="AAPL",
        sec_retrieval_configuration_id=configuration.id,
    )
    get_session.add(configured_owner)
    await get_session.flush()
    valid_research_job_id = configured_owner.id
    job_id = await completed_job(get_session, valid_research_job_id)
    job = await get_session.get(SecFilingProcessingJob, job_id)
    job.chunking_policy = CHUNKING_POLICY.model_dump(mode="json")
    job.embedding_policy = embedding_policy.model_dump(mode="json")
    job.selected_document_count = 1
    citation = await selected_chunk(
        get_session,
        job_id,
        document_name="configured.htm",
        embedding_policy=embedding_policy,
    )

    class Search(RegulatoryFilingChunkEmbeddingRepository):
        fail_keyword = True

        async def keyword_search_selected(self, **kwargs):
            if self.fail_keyword and kwargs["query_text"] == "unfindable":
                raise RuntimeError("keyword search failed")
            return await super().keyword_search_selected(**kwargs)

    class Adapter:
        def __init__(self):
            self.texts = []

        async def embed(self, texts, *, policy):
            self.texts.extend(texts)
            return [[1.0, 0.0, 0.0]]

    search, adapter = Search(get_session), Adapter()
    await search.create_or_reuse(citation.chunk_id, embedding_policy)
    await complete_embeddings(
        search,
        embedding_policy,
        {citation.chunk_id: [1.0, 0.0, 0.0]},
    )
    await get_session.flush()
    store = packet_repository(get_session)
    retrieval = SecFilingRetrievalService(
        SecFilingProcessingJobRepository(get_session), search, adapter
    )
    executor = SecQuestionSetExecutor(store, retrieval, session=get_session)
    with pytest.raises(PermissionError):
        await executor.execute(valid_research_job_id, stranger.user_id)
    assert adapter.texts == []
    with pytest.raises(RuntimeError, match="keyword search failed"):
        await executor.execute(valid_research_job_id, owner.user_id)
    assert (
        await store.get(
            valid_research_job_id,
            owner.user_id,
            configuration=configuration,
        )
        is None
    )
    search.fail_keyword = False
    published = await executor.execute(valid_research_job_id, owner.user_id)
    assert [outcome.results for outcome in published.query_outcomes[2:]] == [(), ()]
    assert [
        outcome.results[0].chunk_id for outcome in published.query_outcomes[:2]
    ] == [citation.chunk_id, citation.chunk_id]
    expected = await retrieval.retrieve_question_set_for_research_job(
        valid_research_job_id,
        owner.user_id,
        configuration.configuration.execution_settings,
        expected_processing_job_id=job_id,
    )
    async with async_sessionmaker(get_session.bind, expire_on_commit=False)() as reader:
        recovered = await packet_repository(reader).get(
            valid_research_job_id,
            owner.user_id,
            configuration=configuration,
        )
    assert recovered == published
    assert recovered.question_rankings == expected
    assert recovered.question_rankings[0].pooled[0].rrf_score == pytest.approx(1.0)
    texts = list(adapter.texts)
    assert await executor.execute(valid_research_job_id, owner.user_id) == published
    assert adapter.texts == texts


async def test_incomplete_packet_is_not_published(
    get_session: AsyncSession, valid_research_job_id: uuid.UUID
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, _, record = await configured_job(get_session, owner.user_id)
    repository = packet_repository(get_session)

    with pytest.raises(ValueError, match="ordered query"):
        await repository.publish(job.id, owner.user_id, (), configuration=record)

    assert await repository.get_for_research_job(job.id, owner.user_id) is None


@pytest.mark.parametrize("retrieval_policy", list(SecEvidenceRetrievalPolicy))
async def test_citation_snapshot_survives_and_other_user_cannot_read(
    get_session: AsyncSession,
    valid_research_job_id: uuid.UUID,
    other_research_job_id: uuid.UUID,
    retrieval_policy,
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    stranger = await get_session.get(ResearchJob, other_research_job_id)
    assert owner is not None and stranger is not None
    job, processing_job_id, record = await configured_job(
        get_session,
        owner.user_id,
        hybrid=retrieval_policy is SecEvidenceRetrievalPolicy.HYBRID,
    )
    result = await selected_chunk(get_session, processing_job_id)
    repository = packet_repository(get_session)
    outcomes = tuple(
        EvidenceQueryOutcome("revenue-query", (result,), method)
        for method in retrieval_policy.search_methods
    )

    published = await repository.publish(
        job.id, owner.user_id, outcomes, configuration=record
    )
    recovered = await repository.get(job.id, owner.user_id, configuration=record)

    assert recovered == published
    assert recovered.query_outcomes[0].results[0].source_url == result.source_url
    assert recovered.query_outcomes[0].results[0].score == 0.94
    assert await repository.get(job.id, stranger.user_id, configuration=record) is None
    with pytest.raises(PermissionError):
        await repository.publish(
            job.id, stranger.user_id, outcomes, configuration=record
        )


@pytest.mark.parametrize("retrieval_policy", list(SecEvidenceRetrievalPolicy))
async def test_citation_from_another_selected_set_is_rejected_without_packet(
    get_session: AsyncSession,
    valid_research_job_id: uuid.UUID,
    other_research_job_id: uuid.UUID,
    retrieval_policy,
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, _, record = await configured_job(
        get_session,
        owner.user_id,
        hybrid=retrieval_policy is SecEvidenceRetrievalPolicy.HYBRID,
    )
    other_job_id = await completed_job(get_session, other_research_job_id)
    other_result = await selected_chunk(get_session, other_job_id)
    repository = packet_repository(get_session)

    with pytest.raises(ValueError, match="Selected Filing Set"):
        await repository.publish(
            job.id,
            owner.user_id,
            tuple(
                EvidenceQueryOutcome("revenue-query", (other_result,), method)
                for method in retrieval_policy.search_methods
            ),
            configuration=record,
        )

    assert await repository.get_for_research_job(job.id, owner.user_id) is None


async def test_deleting_research_job_removes_packet_but_keeps_shared_chunk(
    get_session: AsyncSession, valid_research_job_id: uuid.UUID
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, processing_job_id, record = await configured_job(get_session, owner.user_id)
    result = await selected_chunk(get_session, processing_job_id)
    repository = packet_repository(get_session)
    await repository.publish(
        job.id,
        owner.user_id,
        (EvidenceQueryOutcome(query_id="revenue-query", results=(result,)),),
        configuration=record,
    )

    job_id = job.id
    await get_session.delete(job)
    await get_session.commit()

    assert (
        await get_session.scalar(
            select(SecEvidencePacket).where(SecEvidencePacket.research_job_id == job_id)
        )
        is None
    )
    assert (
        await get_session.scalar(
            select(RegulatoryFilingChunks).where(
                RegulatoryFilingChunks.chunk_id == result.chunk_id
            )
        )
        is not None
    )


async def test_concurrent_publication_reuses_one_packet(
    get_engine: AsyncEngine,
) -> None:
    session_factory = async_sessionmaker(get_engine, expire_on_commit=False)
    async with session_factory() as session:
        user = UserTable(
            username=f"packet-{uuid.uuid4().hex[:8]}",
            email=f"packet-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="test-password-hash",
        )
        session.add(user)
        await session.flush()
        configuration = await SecRetrievalConfigurationRepository(session).register(
            load_retrieval_configuration(
                SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
            ),
            owner_user_id=user.id,
        )
        research_job = ResearchJob(
            user_id=user.id,
            ticker="AAPL",
            status="running",
            sec_retrieval_configuration_id=configuration.id,
        )
        session.add(research_job)
        await session.flush()
        processing_id = await completed_job(session, research_job.id)
        processing = await session.get(SecFilingProcessingJob, processing_id)
        settings = configuration.configuration.execution_settings
        processing.chunking_policy = settings.chunking_policy.model_dump(mode="json")
        processing.embedding_policy = settings.embedding_policy.model_dump(mode="json")
        await session.commit()
        user_id = user.id
        research_job_id = research_job.id

    async def publish_once() -> uuid.UUID:
        async with session_factory() as session:
            outcomes = tuple(
                EvidenceQueryOutcome(query.query_id, (), method)
                for question in settings.question_set.questions
                for query in question.queries
                for method in settings.packet_policy.search_methods
            )
            packet = await packet_repository(session).publish(
                research_job_id,
                user_id,
                outcomes,
                configuration=configuration,
            )
            return packet.id

    try:
        first, second = await asyncio.gather(publish_once(), publish_once())
        assert first == second
        async with session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(SecEvidencePacket).where(
                            SecEvidencePacket.research_job_id == research_job_id
                        )
                    )
                ).scalars()
            )
            assert len(rows) == 1
    finally:
        await delete_user_with_configurations(session_factory, user_id)


async def test_rejected_publication_releases_lock_without_rolling_back_reader(
    get_engine: AsyncEngine,
) -> None:
    session_factory = async_sessionmaker(get_engine, expire_on_commit=False)
    async with session_factory() as session:
        user = UserTable(
            username=f"packet-lock-{uuid.uuid4().hex[:8]}",
            email=f"packet-lock-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="test-password-hash",
        )
        session.add(user)
        await session.flush()
        job, _, record = await configured_job(session, user.id, status="running")
        await session.commit()
        user_id, job_id = user.id, job.id

    try:
        async with session_factory() as reader:
            user = await reader.get(UserTable, user_id)
            assert user is not None
            retained_username = f"reader-kept-{uuid.uuid4().hex[:8]}"
            user.username = retained_username

            with pytest.raises(ValueError, match="scope changed"):
                await packet_repository(reader).publish(
                    job_id,
                    user_id,
                    (EvidenceQueryOutcome(query_id="revenue-query", results=()),),
                    configuration=record,
                    expected_processing_job_id=uuid.uuid4(),
                )

            assert reader.in_transaction()
            assert user in reader.dirty
            async with session_factory() as contender:
                locked_job = await contender.scalar(
                    select(ResearchJob)
                    .where(ResearchJob.id == job_id)
                    .with_for_update(nowait=True)
                )
                assert locked_job is not None
            await reader.commit()
        async with session_factory() as session:
            user = await session.get(UserTable, user_id)
            assert user is not None
            assert user.username == retained_username
    finally:
        await delete_user_with_configurations(session_factory, user_id)


async def test_concurrent_question_set_execution_publishes_one_packet(
    get_engine: AsyncEngine,
) -> None:
    session_factory = async_sessionmaker(get_engine, expire_on_commit=False)
    async with session_factory() as session:
        user = UserTable(
            username=f"execute-{uuid.uuid4().hex[:8]}",
            email=f"execute-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="test-password-hash",
        )
        session.add(user)
        await session.flush()
        research_job, processing_job_id, _ = await configured_job(
            session, user.id, status="running"
        )
        citation = await selected_chunk(session, processing_job_id)
        embeddings = RegulatoryFilingChunkEmbeddingRepository(session)
        await embeddings.create_or_reuse(citation.chunk_id, LEGACY_EMBEDDING_POLICY)
        await complete_embeddings(
            embeddings,
            LEGACY_EMBEDDING_POLICY,
            {
                citation.chunk_id: [1.0]
                + [0.0] * (LEGACY_EMBEDDING_POLICY.embedding_dimension - 1)
            },
        )
        processing_job = await session.get(SecFilingProcessingJob, processing_job_id)
        assert processing_job is not None
        processing_job.selected_document_count = 1
        await session.commit()
        user_id, research_job_id = user.id, research_job.id

    retrieval = SimpleNamespace(
        retrieve_question_set_for_research_job=AsyncMock(
            return_value=(
                pool_question("revenue", (EvidenceQueryOutcome("revenue-query", ()),)),
            )
        )
    )

    async def execute_once() -> uuid.UUID:
        async with session_factory() as session:
            packet = await SecQuestionSetExecutor(
                packet_repository(session), retrieval, session=session
            ).execute(research_job_id, user_id)
            return packet.id

    try:
        first, second = await asyncio.gather(execute_once(), execute_once())
        assert first == second
        async with session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(SecEvidencePacket).where(
                            SecEvidencePacket.research_job_id == research_job_id
                        )
                    )
                ).scalars()
            )
            assert len(rows) == 1
    finally:
        await delete_user_with_configurations(session_factory, user_id)
        async with session_factory() as session:
            await session.execute(
                delete(RegulatoryFilingChunkEmbedding).where(
                    RegulatoryFilingChunkEmbedding.chunk_id == citation.chunk_id
                )
            )
            await session.execute(
                delete(Document).where(Document.id == citation.document_id)
            )
            await session.commit()


async def test_database_rejects_citation_outside_packet_selection(
    get_session: AsyncSession,
    valid_research_job_id: uuid.UUID,
    other_research_job_id: uuid.UUID,
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, _, record = await configured_job(get_session, owner.user_id)
    other_job_id = await completed_job(get_session, other_research_job_id)
    other_result = await selected_chunk(get_session, other_job_id)
    packet = await packet_repository(get_session).publish(
        job.id,
        owner.user_id,
        (EvidenceQueryOutcome(query_id="revenue-query", results=()),),
        configuration=record,
    )
    query_row = await get_session.scalar(
        select(SecEvidencePacketQuery).where(
            SecEvidencePacketQuery.packet_id == packet.id
        )
    )
    assert query_row is not None

    with pytest.raises(IntegrityError, match="fk_sec_citation_selected_document"):
        async with get_session.begin_nested():
            get_session.add(
                SecEvidencePacketCitation(
                    query_id=query_row.id,
                    packet_id=packet.id,
                    processing_job_id=packet.processing_job_id,
                    filing_document_id=other_result.document_id,
                    chunking_operation_id=other_result.operation_id,
                    chunk_id=other_result.chunk_id,
                    rank=0,
                    citation_snapshot=other_result.model_dump(mode="json"),
                )
            )
            await get_session.flush()


async def test_every_query_must_succeed_in_question_set_order(
    get_session: AsyncSession, valid_research_job_id: uuid.UUID
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    payload = question_set().model_dump(mode="json")
    payload.pop("content_digest")
    payload["questions"].append(
        {
            "question_id": "risks",
            "category": "risks",
            "research_question": "What are the main risks?",
            "queries": [
                {
                    "question_id": "risks",
                    "query_id": "risk-query",
                    "query": "principal risks",
                    "result_limit": 2,
                }
            ],
        }
    )
    questions = QuestionSet.model_validate(payload)
    job, _, record = await configured_job(
        get_session, owner.user_id, questions=questions
    )
    repository = packet_repository(get_session)
    reversed_outcomes = (
        EvidenceQueryOutcome(query_id="risk-query", results=()),
        EvidenceQueryOutcome(query_id="revenue-query", results=()),
    )
    with pytest.raises(ValueError, match="ordered query"):
        await repository.publish(
            job.id, owner.user_id, reversed_outcomes, configuration=record
        )
    assert await repository.get_for_research_job(job.id, owner.user_id) is None

    ordered_outcomes = tuple(reversed(reversed_outcomes))
    published = await repository.publish(
        job.id, owner.user_id, ordered_outcomes, configuration=record
    )
    assert published.query_outcomes == ordered_outcomes
    assert await repository.get_for_research_job(job.id, owner.user_id) == published


async def test_running_sec_job_cannot_publish_packet(
    get_session: AsyncSession, valid_research_job_id: uuid.UUID
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, processing_job_id, record = await configured_job(get_session, owner.user_id)
    processing_job = await get_session.get(SecFilingProcessingJob, processing_job_id)
    assert processing_job is not None
    processing_job.status = SecFilingProcessingJobStatus.RUNNING
    await get_session.flush()

    with pytest.raises(ValueError, match="must be completed"):
        await packet_repository(get_session).publish(
            job.id,
            owner.user_id,
            (EvidenceQueryOutcome(query_id="revenue-query", results=()),),
            configuration=record,
        )


async def test_execution_scope_requires_owned_completed_nonempty_selected_set(
    get_session: AsyncSession,
    valid_research_job_id: uuid.UUID,
    other_research_job_id: uuid.UUID,
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    stranger = await get_session.get(ResearchJob, other_research_job_id)
    assert owner is not None and stranger is not None
    repository = packet_repository(get_session)

    with pytest.raises(PermissionError):
        await repository.require_ready_scope(valid_research_job_id, stranger.user_id)
    with pytest.raises(ValueError, match="no authoritative"):
        await repository.require_ready_scope(valid_research_job_id, owner.user_id)

    processing_job_id = await completed_job(get_session, valid_research_job_id)
    processing_job = await get_session.get(SecFilingProcessingJob, processing_job_id)
    assert processing_job is not None
    for status in (
        SecFilingProcessingJobStatus.RUNNING,
        SecFilingProcessingJobStatus.FAILED,
    ):
        processing_job.status = status
        await get_session.flush()
        with pytest.raises(ValueError, match="must be completed"):
            await repository.require_ready_scope(valid_research_job_id, owner.user_id)

    processing_job.status = SecFilingProcessingJobStatus.COMPLETED
    await get_session.flush()
    with pytest.raises(ValueError, match="empty"):
        await repository.require_ready_scope(valid_research_job_id, owner.user_id)
    await selected_chunk(get_session, processing_job_id)
    with pytest.raises(ValueError, match="incomplete"):
        await repository.require_ready_scope(valid_research_job_id, owner.user_id)
    processing_job.selected_document_count = 1
    await get_session.flush()
    assert (
        await repository.require_ready_scope(valid_research_job_id, owner.user_id)
        == processing_job_id
    )

    processing_job.ticker = "MSFT"
    await get_session.flush()
    with pytest.raises(ValueError, match="does not match"):
        await repository.require_ready_scope(valid_research_job_id, owner.user_id)


async def test_internal_retrieval_authorizes_through_research_job(
    get_session: AsyncSession,
    valid_research_job_id: uuid.UUID,
    other_research_job_id: uuid.UUID,
) -> None:
    await completed_job(get_session, valid_research_job_id)
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    stranger = await get_session.get(ResearchJob, other_research_job_id)
    assert owner is not None and stranger is not None
    jobs = SecFilingProcessingJobRepository(get_session)

    assert (
        await jobs.get_for_research_job(valid_research_job_id, owner.user_id)
    ) is not None
    assert (
        await jobs.get_for_research_job(valid_research_job_id, stranger.user_id)
    ) is None
    assert (
        await jobs.get_for_research_job(other_research_job_id, stranger.user_id)
    ) is None


async def test_publication_rejects_changed_research_job_scope(
    get_session: AsyncSession, valid_research_job_id: uuid.UUID
) -> None:
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    job, _, record = await configured_job(get_session, owner.user_id)
    repository = packet_repository(get_session)

    with pytest.raises(ValueError, match="scope changed"):
        await repository.publish(
            job.id,
            owner.user_id,
            (EvidenceQueryOutcome(query_id="revenue-query", results=()),),
            configuration=record,
            expected_processing_job_id=uuid.uuid4(),
        )
    assert await repository.get_for_research_job(job.id, owner.user_id) is None


async def test_database_failure_rolls_back_entire_packet(
    get_engine: AsyncEngine,
) -> None:
    session_factory = async_sessionmaker(get_engine, expire_on_commit=False)
    async with session_factory() as session:
        user = UserTable(
            username=f"packet-fail-{uuid.uuid4().hex[:8]}",
            email=f"packet-fail-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="test-password-hash",
        )
        session.add(user)
        await session.flush()
        research_job, processing_job_id, record = await configured_job(
            session, user.id, status="running"
        )
        result = await selected_chunk(session, processing_job_id)
        await session.commit()
        user_id = user.id
        research_job_id = research_job.id

    try:
        async with session_factory() as session:
            invalid_result = result.model_copy(update={"score": float("nan")})
            with pytest.raises(DBAPIError):
                await packet_repository(session).publish(
                    research_job_id,
                    user_id,
                    (
                        EvidenceQueryOutcome(
                            query_id="revenue-query", results=(invalid_result,)
                        ),
                    ),
                    configuration=record,
                )
            assert (
                await packet_repository(session).get_for_research_job(
                    research_job_id, user_id
                )
                is None
            )
            unserializable_result = result.model_copy(update={"content": object()})
            with pytest.raises(PydanticSerializationError):
                await packet_repository(session).publish(
                    research_job_id,
                    user_id,
                    (
                        EvidenceQueryOutcome(
                            query_id="revenue-query", results=(unserializable_result,)
                        ),
                    ),
                    configuration=record,
                )
            await session.commit()
            assert (
                await packet_repository(session).get_for_research_job(
                    research_job_id, user_id
                )
                is None
            )
            assert await session.get(ResearchJob, research_job_id) is not None
    finally:
        await delete_user_with_configurations(session_factory, user_id)
        async with session_factory() as session:
            await session.execute(
                delete(Document).where(Document.id == result.document_id)
            )
            await session.commit()


@pytest.mark.parametrize("selection_k, expected_ids", [(8, "abfcgdhe"), (3, "abf")])
async def test_executor_selects_each_question_from_pinned_k_after_source_yaml_changes(
    get_session: AsyncSession,
    valid_research_job_id: uuid.UUID,
    tmp_path: Path,
    selection_k: int,
    expected_ids: str,
) -> None:
    """Recover independent full, short, and empty selections from registered snapshots."""
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    assert owner is not None
    question_payload = question_set().model_dump(
        mode="json", exclude={"content_digest"}
    )
    queries = question_payload["questions"][0]["queries"]
    queries[0]["result_limit"] = 5
    queries.append(
        {
            "question_id": "revenue",
            "query_id": "other-query",
            "query": "other sources",
            "result_limit": 5,
        }
    )
    for question_id in ("short", "empty"):
        question_payload["questions"].append(
            {
                "question_id": question_id,
                "category": "business",
                "research_question": question_id,
                "queries": [
                    {
                        "question_id": question_id,
                        "query_id": f"{question_id}-query",
                        "query": question_id,
                        "result_limit": 5,
                    }
                ],
            }
        )
    question_path = tmp_path / "questions.yaml"
    question_path.write_text(yaml.safe_dump(question_payload), encoding="utf-8")
    payload = load_retrieval_configuration(
        SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
    ).model_dump(mode="json", exclude={"execution_digest"})
    payload["execution_settings"]["question_set"] = {"path": "questions.yaml"}
    payload["execution_settings"]["evidence_selection"]["k"] = selection_k
    configuration_path = tmp_path / "private.yaml"
    configuration_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    record = await SecRetrievalConfigurationRepository(get_session).register(
        load_retrieval_configuration(configuration_path), owner_user_id=owner.user_id
    )
    job = ResearchJob(
        user_id=owner.user_id, ticker="AAPL", sec_retrieval_configuration_id=record.id
    )
    get_session.add(job)
    await get_session.flush()
    processing_id = await completed_job(get_session, job.id)
    processing = await get_session.get(SecFilingProcessingJob, processing_id)
    assert processing is not None
    settings = record.configuration.execution_settings
    processing.chunking_policy = settings.chunking_policy.model_dump(mode="json")
    processing.embedding_policy = settings.embedding_policy.model_dump(mode="json")
    processing.selected_document_count = 9
    prefix = uuid.uuid4().hex
    embeddings = RegulatoryFilingChunkEmbeddingRepository(get_session)
    citations = {}
    for label in "abcdefghi":
        citations[label] = await selected_chunk(
            get_session,
            processing_id,
            chunk_id=f"{prefix}-{label}",
            document_name=f"{prefix}-{label}.htm",
            chunking_policy=settings.chunking_policy,
            embedding_policy=settings.embedding_policy,
        )
        await embeddings.create_or_reuse(
            citations[label].chunk_id, settings.embedding_policy
        )
    # Ranking is controlled below, but every selected filing must be searchable.
    vector = [1.0] + [0.0] * (settings.embedding_policy.embedding_dimension - 1)
    await complete_embeddings(
        embeddings,
        settings.embedding_policy,
        {citation.chunk_id: vector for citation in citations.values()},
    )

    class Adapter:
        async def embed(self, texts, *, policy):
            """Encode the fixed-query identity for controlled search results."""
            query_index = {
                "revenue sources": 0,
                "other sources": 1,
                "short": 2,
                "empty": 3,
            }[texts[0].removeprefix(policy.query_prefix)]
            return [[float(query_index)]]

    class Search:
        async def similarity_search_selected(self, **kwargs):
            """Supply five-result semantic lists within the prepared filing scope."""
            assert kwargs["top_k"] == 5
            labels = ("abcde", "afghi", "i", "")[int(kwargs["query_embedding"][0])]
            return [citations[label] for label in labels]

        async def keyword_search_selected(self, **kwargs):
            """Supply overlapping keyword lists with the unchanged query budget."""
            assert kwargs["top_k"] == 5
            labels = {
                "revenue sources": "afghi",
                "other sources": "abcde",
                "short": "i",
                "empty": "",
            }[kwargs["query_text"]]
            return [citations[label] for label in labels]

    store = packet_repository(get_session)
    executor = SecQuestionSetExecutor(
        store,
        SecFilingRetrievalService(
            SecFilingProcessingJobRepository(get_session), Search(), Adapter()
        ),
        session=get_session,
    )
    # Both source assets may change after the job is pinned, even before execution.
    payload["execution_settings"]["evidence_selection"]["k"] = 1
    configuration_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    question_path.write_text("questions: []\n", encoding="utf-8")
    published = await executor.execute(job.id, owner.user_id)

    async with async_sessionmaker(get_session.bind, expire_on_commit=False)() as reader:
        repository = packet_repository(reader)
        recovered = await repository.get_for_research_job(job.id, owner.user_id)
        with pytest.raises(PermissionError, match="not owned"):
            await repository.get_for_research_job(job.id, uuid.uuid4())
    assert recovered == published
    assert recovered is not None
    assert recovered.selected_evidence == published.selected_evidence
    selected = recovered.selected_evidence
    assert [item.chunk for item in selected["revenue"]] == [
        citations[label] for label in expected_ids
    ]
    assert [item.chunk for item in selected["short"]] == [citations["i"]]
    assert selected["empty"] == ()
    assert [item.chunk.chunk_id for item in recovered.question_rankings[0].pooled] == [
        citations[label].chunk_id for label in "abfcgdhei"
    ]
    assert [len(outcome.results) for outcome in recovered.query_outcomes] == [
        5,
        5,
        5,
        5,
        1,
        1,
        0,
        0,
    ]
    assert recovered.evidence_selection == settings.evidence_selection
    assert await executor.execute(job.id, owner.user_id) == published


@pytest.mark.parametrize("hybrid", [True, False])
@pytest.mark.parametrize("selection_k", [1, 8])
async def test_configured_packet_recovers_pinned_nondefault_fusion_and_reuses(
    get_session,
    valid_research_job_id,
    hybrid,
    selection_k,
):
    owner = await get_session.get(ResearchJob, valid_research_job_id)
    payload = load_retrieval_configuration(
        SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
    ).model_dump(mode="json", exclude={"execution_digest"})
    payload["execution_settings"]["question_set"] = question_set().model_dump(
        mode="json"
    )
    payload["execution_settings"]["retrieval_policy"]["rrf_k"] = 1
    payload["execution_settings"]["keyword_policy"]["enabled"] = hybrid
    payload["execution_settings"]["evidence_selection"]["k"] = selection_k
    record = await SecRetrievalConfigurationRepository(get_session).register(
        SecRetrievalConfiguration.model_validate(payload),
        owner_user_id=owner.user_id,
    )
    job = ResearchJob(
        user_id=owner.user_id, ticker="AAPL", sec_retrieval_configuration_id=record.id
    )
    get_session.add(job)
    await get_session.flush()
    processing_id = await completed_job(get_session, job.id)
    processing = await get_session.get(SecFilingProcessingJob, processing_id)
    settings = record.configuration.execution_settings
    processing.chunking_policy = settings.chunking_policy.model_dump(mode="json")
    processing.embedding_policy = settings.embedding_policy.model_dump(mode="json")
    first = await selected_chunk(
        get_session,
        processing_id,
        chunking_policy=settings.chunking_policy,
        embedding_policy=settings.embedding_policy,
    )
    second = await selected_chunk(
        get_session,
        processing_id,
        document_name="other.htm",
        chunking_policy=settings.chunking_policy,
        embedding_policy=settings.embedding_policy,
    )
    outcomes = (EvidenceQueryOutcome("revenue-query", (first, second)),)
    if hybrid:
        outcomes += (
            EvidenceQueryOutcome("revenue-query", (second,), SearchMethod.KEYWORD),
        )
    await get_session.flush()
    repository = packet_repository(get_session)
    with pytest.raises(ValueError, match="every ordered query"):
        await repository.publish(
            job.id, owner.user_id, outcomes[:-1], configuration=record
        )
    assert await repository.get(job.id, owner.user_id, configuration=record) is None
    published = await repository.publish(
        job.id,
        owner.user_id,
        outcomes,
        configuration=record,
    )
    recovered = await repository.get(
        job.id,
        owner.user_id,
        configuration=record,
    )
    assert recovered == published
    assert recovered.configuration_record_id == record.id
    assert (
        recovered.configuration_execution_digest
        == record.configuration.execution_digest
    )
    assert recovered.rrf_k == 1
    assert recovered.question_rankings[0].pooled[0].chunk.chunk_id == (
        second.chunk_id if hybrid else first.chunk_id
    )
    assert recovered.question_rankings[0].pooled[0].rrf_score == pytest.approx(
        5 / 6 if hybrid else 0.5
    )
    assert recovered.question_rankings == published.question_rankings
    selected = recovered.selected_evidence["revenue"]
    assert recovered.evidence_selection == settings.evidence_selection
    assert selected == published.selected_evidence["revenue"]
    assert len(selected) == min(selection_k, 2)
    assert selected[0].chunk == (second if hybrid else first)
    assert len(recovered.question_rankings[0].pooled) == 2
    assert recovered.query_outcomes == outcomes
    assert (
        await repository.publish(job.id, owner.user_id, outcomes, configuration=record)
        == published
    )
    await completed_job(get_session, valid_research_job_id)
    with pytest.raises(ValueError, match="configuration"):
        await repository.publish(
            valid_research_job_id,
            owner.user_id,
            outcomes,
            configuration=record,
        )

    for identity in (
        {},
        {
            "configuration_record_id": record.id,
            "configuration_execution_digest": "a" * 64,
        },
        {
            "configuration_record_id": uuid.uuid4(),
            "configuration_execution_digest": record.configuration.execution_digest,
        },
    ):
        with pytest.raises(IntegrityError):
            async with get_session.begin_nested():
                get_session.add(
                    SecEvidencePacket(
                        research_job_id=job.id,
                        processing_job_id=processing_id,
                        question_set_id="bypass",
                        question_set_version="v1",
                        question_set_snapshot=question_set().model_dump(mode="json"),
                        content_digest=question_set().content_digest,
                        **identity,
                    )
                )
                await get_session.flush()
