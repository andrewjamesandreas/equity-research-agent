"""Fixture tests for the graph-independent SEC Question Set execution seam."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_jobs.sec_evidence.packets import SecQuestionSetExecutor
from app.services.research_jobs.sec_evidence.retrieval import (
    PublishedEvidencePacket,
    EvidenceQueryOutcome,
    pool_question,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SearchMethod,
    SecEvidenceRetrievalPolicy,
)
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)
from app.services.documents.regulatory_filings.policies import (
    FilingSection,
    RetrievedChunk,
)
from database.crud.documents.sec_retrieval_configurations import (
    RegisteredSecRetrievalConfiguration,
)


RESEARCH_JOB_ID = UUID("00000000-0000-0000-0000-000000000001")
USER_ID = UUID("00000000-0000-0000-0000-000000000002")
PROCESSING_JOB_ID = UUID("00000000-0000-0000-0000-000000000003")


def question_set() -> QuestionSet:
    return QuestionSet.model_validate(
        {
            "set_id": "fixture-sec",
            "version": "v1",
            "questions": [
                {
                    "question_id": "business",
                    "category": "business",
                    "research_question": "How does revenue grow?",
                    "queries": [
                        {
                            "question_id": "business",
                            "query_id": "revenue",
                            "query": "revenue growth",
                            "result_limit": 2,
                            "filters": {"form_type": "10-K"},
                        },
                        {
                            "question_id": "business",
                            "query_id": "margin",
                            "query": "margin trends",
                            "result_limit": 1,
                        },
                    ],
                },
                {
                    "question_id": "risk",
                    "category": "risk",
                    "research_question": "What are the risks?",
                    "queries": [
                        {
                            "question_id": "risk",
                            "query_id": "risk",
                            "query": "principal risks",
                            "result_limit": 3,
                            "filters": {"filing_section": "risk_factors"},
                        }
                    ],
                },
            ],
        }
    )


def citation(chunk_id: str, score: float) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        content="Cited filing text",
        score=score,
        document_id=101,
        filing_section=FilingSection.BUSINESS,
        section_heading="Business",
        source_anchor="item-1",
        source_url="https://www.sec.gov/Archives/filing.htm",
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="filing.htm",
        form_type="10-K",
        filing_date="2025-02-01",
        operation_id=UUID("00000000-0000-0000-0000-000000000004"),
        document_sha256="a" * 64,
        chunking_policy_id="sec_document",
        chunking_policy_version="v1",
        embedding_policy_id="sentence_transformers",
        embedding_policy_version="v1",
        embedding_model="all-MiniLM-L6-v2",
        embedding_model_revision="main",
        section_path="item_1",
        start_offset=0,
        end_offset=17,
        chunk_index=0,
    )


def pinned_configuration(
    *, hybrid: bool = False, rrf_k: int = 60
) -> RegisteredSecRetrievalConfiguration:
    payload = load_retrieval_configuration().model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"]["question_set"] = question_set().model_dump(
        mode="json"
    )
    payload["execution_settings"]["retrieval_policy"]["rrf_k"] = rrf_k
    payload["execution_settings"]["keyword_policy"]["enabled"] = hybrid
    return RegisteredSecRetrievalConfiguration(
        UUID(int=10),
        SecRetrievalConfiguration.model_validate(payload),
        "user_private",
        USER_ID,
        datetime.now(timezone.utc),
    )


class PacketStore:
    def __init__(
        self, configuration: RegisteredSecRetrievalConfiguration | None = None
    ) -> None:
        self.configuration = configuration or pinned_configuration()
        self.packet = None
        self.ready = True
        self.lock = asyncio.Lock()
        self.calls = []

    async def get_pinned_configuration(self, research_job_id, user_id):
        if user_id != USER_ID:
            raise PermissionError("ResearchJob is not owned by this user")
        return self.configuration

    async def first_unsearchable_filing(
        self, research_job_id, user_id, processing_job_id, settings
    ):
        assert processing_job_id == PROCESSING_JOB_ID
        assert settings == self.configuration.configuration.execution_settings
        self.calls.append(("searchable", research_job_id, user_id))
        return None

    async def require_ready_scope(self, research_job_id, user_id):
        self.calls.append(("ready", research_job_id, user_id))
        if user_id != USER_ID:
            raise PermissionError("ResearchJob is not owned by this user")
        if not self.ready:
            raise ValueError("Selected Filing Set is empty")
        return PROCESSING_JOB_ID

    async def get(self, research_job_id, user_id, *, configuration):
        self.calls.append(("get", research_job_id, user_id))
        return self.packet

    async def publish(
        self,
        research_job_id,
        user_id,
        outcomes,
        *,
        configuration,
        expected_processing_job_id=None,
    ):
        settings = configuration.configuration.execution_settings
        async with self.lock:
            if expected_processing_job_id != PROCESSING_JOB_ID:
                raise ValueError(
                    "ResearchJob SEC scope changed during packet execution"
                )
            if self.packet is None:
                self.packet = PublishedEvidencePacket(
                    id=UUID("00000000-0000-0000-0000-000000000005"),
                    research_job_id=research_job_id,
                    processing_job_id=PROCESSING_JOB_ID,
                    question_set=settings.question_set,
                    query_outcomes=outcomes,
                    retrieval_policy_id=settings.packet_policy.value,
                    rrf_k=settings.retrieval_policy.rrf_k,
                    configuration_record_id=configuration.id,
                    configuration_execution_digest=configuration.configuration.execution_digest,
                )
            return self.packet


class Retrieval:
    def __init__(self, results=None, failure=None) -> None:
        self.results = results or {}
        self.failure = failure
        self.calls = []

    async def retrieve_question_set_for_research_job(
        self,
        research_job_id,
        user_id,
        execution_settings,
        *,
        expected_processing_job_id,
    ):
        if expected_processing_job_id != PROCESSING_JOB_ID:
            raise ValueError("ResearchJob SEC scope changed during packet execution")
        rankings = []
        for question in execution_settings.question_set.questions:
            queries = []
            for query in question.queries:
                self.calls.append(
                    (
                        research_job_id,
                        user_id,
                        query.query,
                        expected_processing_job_id,
                        query.result_limit,
                        query.filters,
                    )
                )
                if query.query == self.failure:
                    raise RuntimeError("retrieval failed")
                await asyncio.sleep(0)
                queries.append(
                    EvidenceQueryOutcome(
                        query.query_id, tuple(self.results.get(query.query, []))
                    )
                )
                if (
                    execution_settings.packet_policy
                    is SecEvidenceRetrievalPolicy.HYBRID
                ):
                    queries.append(
                        EvidenceQueryOutcome(query.query_id, (), SearchMethod.KEYWORD)
                    )
            rankings.append(
                pool_question(
                    question.question_id,
                    tuple(queries),
                    rrf_k=execution_settings.retrieval_policy.rrf_k,
                )
            )
        return tuple(rankings)


async def test_runs_fixed_queries_in_order_with_ranked_citations_and_empty_success():
    store = PacketStore()
    first, second = citation("first", 0.9), citation("second", 0.8)
    retrieval = Retrieval(
        {"revenue growth": [first, second], "principal risks": [citation("risk", 0.7)]}
    )

    packet = await SecQuestionSetExecutor(
        store, retrieval, session=AsyncMock(spec=AsyncSession)
    ).execute(RESEARCH_JOB_ID, USER_ID)

    assert [outcome.query_id for outcome in packet.query_outcomes] == [
        "revenue",
        "margin",
        "risk",
    ]
    assert [result.chunk_id for result in packet.query_outcomes[0].results] == [
        "first",
        "second",
    ]
    assert [item.chunk.chunk_id for item in packet.question_rankings[0].pooled] == [
        "first",
        "second",
    ]
    assert packet.query_outcomes[1].results == ()
    assert packet.query_outcomes[0].results[0].source_url == first.source_url
    assert [call[2] for call in retrieval.calls] == [
        "revenue growth",
        "margin trends",
        "principal risks",
    ]
    assert all(call[:2] == (RESEARCH_JOB_ID, USER_ID) for call in retrieval.calls)
    assert all(call[3] == PROCESSING_JOB_ID for call in retrieval.calls)
    assert retrieval.calls[0][4] == 2
    assert retrieval.calls[0][5].form_type == "10-K"
    assert retrieval.calls[2][5].filing_section == FilingSection.RISK_FACTORS


async def test_rejects_unready_or_unowned_scope_before_retrieval():
    store, retrieval = PacketStore(), Retrieval()
    executor = SecQuestionSetExecutor(
        store, retrieval, session=AsyncMock(spec=AsyncSession)
    )
    with pytest.raises(PermissionError):
        await executor.execute(RESEARCH_JOB_ID, UUID(int=99))
    store.ready = False
    with pytest.raises(ValueError, match="empty"):
        await executor.execute(RESEARCH_JOB_ID, USER_ID)
    assert retrieval.calls == []


async def test_failure_publishes_nothing_and_completed_packet_is_reused_without_search():
    store = PacketStore()
    retrieval = Retrieval(failure="margin trends")
    executor = SecQuestionSetExecutor(
        store, retrieval, session=AsyncMock(spec=AsyncSession)
    )
    with pytest.raises(RuntimeError, match="retrieval failed"):
        await executor.execute(RESEARCH_JOB_ID, USER_ID)
    assert store.packet is None

    retrieval.failure = None
    first = await executor.execute(RESEARCH_JOB_ID, USER_ID)
    calls = len(retrieval.calls)
    assert await executor.execute(RESEARCH_JOB_ID, USER_ID) == first
    assert len(retrieval.calls) == calls


async def test_concurrent_calls_publish_one_complete_packet():
    store, retrieval = PacketStore(), Retrieval()
    executor = SecQuestionSetExecutor(
        store, retrieval, session=AsyncMock(spec=AsyncSession)
    )
    first, second = await asyncio.gather(
        executor.execute(RESEARCH_JOB_ID, USER_ID),
        executor.execute(RESEARCH_JOB_ID, USER_ID),
    )
    assert first.id == second.id == store.packet.id
    assert len(first.query_outcomes) == 3


async def test_executor_runs_job_snapshot_with_pinned_hybrid_and_fusion_then_reuses():
    configuration = pinned_configuration(hybrid=True, rrf_k=1)
    store, retrieval = (
        PacketStore(configuration),
        Retrieval({"revenue growth": [citation("a", 0.9)]}),
    )
    executor = SecQuestionSetExecutor(
        store, retrieval, session=AsyncMock(spec=AsyncSession)
    )
    packet = await executor.execute(RESEARCH_JOB_ID, USER_ID)
    assert (
        packet.question_set
        == configuration.configuration.execution_settings.question_set
    )
    assert packet.configuration_record_id == UUID(int=10)
    assert packet.retrieval_policy_id == "rrf_hybrid"
    assert [
        (outcome.query_id, outcome.search_method) for outcome in packet.query_outcomes
    ] == [
        ("revenue", "semantic"),
        ("revenue", "keyword"),
        ("margin", "semantic"),
        ("margin", "keyword"),
        ("risk", "semantic"),
        ("risk", "keyword"),
    ]
    assert packet.query_outcomes[1].results == ()
    assert packet.question_rankings[0].pooled[0].rrf_score == 0.5
    calls = len(retrieval.calls)
    assert await executor.execute(RESEARCH_JOB_ID, USER_ID) == packet
    assert store.calls.count(("searchable", RESEARCH_JOB_ID, USER_ID)) == 1
    assert len(retrieval.calls) == calls


async def test_unconfigured_execution_fails_with_configuration_error():
    store, retrieval = PacketStore(), Retrieval()
    store.configuration = None
    with pytest.raises(ValueError, match="configuration"):
        await SecQuestionSetExecutor(
            store, retrieval, session=AsyncMock(spec=AsyncSession)
        ).execute(RESEARCH_JOB_ID, USER_ID)
    assert store.calls == []
    assert retrieval.calls == []
