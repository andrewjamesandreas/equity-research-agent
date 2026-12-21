"""Public retrieval seam for a completed Selected Filing Set."""

from dataclasses import dataclass
from uuid import UUID

import pytest

from app.services.research_jobs.sec_evidence.retrieval import SecFilingRetrievalService
from app.services.research_jobs.sec_evidence.retrieval import RRF_K
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    ChunkingPolicy,
    EmbeddingPolicy,
    FilingSection,
    RetrievedChunk,
    resolve_embedding_policy,
)
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    RetrievalExecutionSettings,
    load_retrieval_configuration,
)
from database.documents.models import SecFilingProcessingJobStatus


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy
LEGACY_EMBEDDING_POLICY = resolve_embedding_policy(
    policy_id="sentence_transformers", version="v1"
)


POLICY = LEGACY_EMBEDDING_POLICY
BGE_POLICY = EmbeddingPolicy(
    policy_id="sentence_transformers",
    version="v2",
    model="BAAI/bge-base-en-v1.5",
    model_revision="a5beb1e3e68b9ab74eb54cfd186867f64f240e1a",
    embedding_dimension=768,
    normalization=True,
    query_prefix="Represent this sentence for searching relevant passages: ",
    batch_size=32,
)
JOB_ID = UUID("00000000-0000-0000-0000-000000000001")
USER_ID = UUID("00000000-0000-0000-0000-000000000002")
RESEARCH_JOB_ID = UUID("00000000-0000-0000-0000-000000000004")


@dataclass
class _Job:
    id: UUID = JOB_ID
    status: SecFilingProcessingJobStatus = SecFilingProcessingJobStatus.COMPLETED
    chunking_policy: dict = None  # type: ignore[assignment]
    embedding_policy: dict = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.chunking_policy = CHUNKING_POLICY.model_dump(mode="json")
        self.embedding_policy = POLICY.model_dump(mode="json")


def _pinned_settings(
    questions: QuestionSet,
    *,
    hybrid: bool = False,
    chunking: ChunkingPolicy = CHUNKING_POLICY,
    embedding: EmbeddingPolicy = POLICY,
) -> RetrievalExecutionSettings:
    """Pin the questions with the policies prepared by the default ``_Job``."""
    payload = load_retrieval_configuration().execution_settings.model_dump(mode="json")
    payload.update(
        question_set=questions.model_dump(mode="json"),
        chunking_policy=chunking.model_dump(mode="json"),
        embedding_policy=embedding.model_dump(mode="json"),
    )
    payload["retrieval_policy"]["rrf_k"] = RRF_K
    payload["keyword_policy"]["enabled"] = hybrid
    return RetrievalExecutionSettings.model_validate(payload)


class _Jobs:
    async def retrieval_document_ids_for_research_job(self, research_job_id, user_id):
        return None

    def __init__(self, job: _Job | None) -> None:
        self.job = job
        self.calls = []

    async def get_for_research_job(self, research_job_id, user_id):
        self.calls.append((research_job_id, user_id))
        if (research_job_id, user_id) != (RESEARCH_JOB_ID, USER_ID):
            return None
        return self.job


class _Adapter:
    def __init__(self) -> None:
        self.calls = []

    async def embed(self, texts, *, policy):
        self.calls.append((list(texts), policy))
        return [[1.0, 0.0, 0.0]]


class _Embeddings:
    def __init__(self, results=()) -> None:
        self.results = list(results)
        self.calls = []

    async def similarity_search_selected(self, **kwargs):
        self.calls.append(kwargs)
        return self.results


def _result(chunk_id="chunk-a", document_id=1, *, score=0.9):
    return RetrievedChunk(
        chunk_id=chunk_id,
        content="citation text",
        score=score,
        document_id=document_id,
        filing_section=FilingSection.BUSINESS,
        section_heading="Business",
        source_anchor="item-1",
        source_url="https://www.sec.gov/Archives/a.htm",
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="a.htm",
        form_type="10-K",
        filing_date="2025-02-01",
        operation_id=UUID("00000000-0000-0000-0000-000000000003"),
        document_sha256="a" * 64,
        chunking_policy_id="sec_document",
        chunking_policy_version="v1",
        embedding_policy_id=POLICY.policy_id,
        embedding_policy_version=POLICY.version,
        embedding_model=POLICY.model,
        embedding_model_revision=POLICY.model_revision,
        section_path="part_i/item_1",
        start_offset=0,
        end_offset=13,
        chunk_index=0,
    )


async def _retrieve_champion_questions(job: _Job, settings, adapter=None):
    search = _Embeddings([_result()])
    service = SecFilingRetrievalService(_Jobs(job), search, adapter or _Adapter())
    rankings = await service.retrieve_question_set_for_research_job(
        RESEARCH_JOB_ID, USER_ID, settings, expected_processing_job_id=JOB_ID
    )
    return rankings, search


async def test_question_search_applies_pinned_model_query_prefix():
    job = _Job()
    job.embedding_policy = BGE_POLICY.model_dump(mode="json")
    adapter = _Adapter()
    questions = load_retrieval_configuration().execution_settings.question_set
    settings = _pinned_settings(questions, embedding=BGE_POLICY)

    await _retrieve_champion_questions(job, settings, adapter)

    first_query = questions.questions[0].queries[0].query
    assert adapter.calls[0] == ([BGE_POLICY.query_prefix + first_query], BGE_POLICY)


async def test_question_search_rejects_changed_production_policy_snapshot():
    job = _Job()
    job.embedding_policy = {
        **LEGACY_EMBEDDING_POLICY.model_dump(mode="json"),
        "embedding_dimension": 768,
    }
    questions = load_retrieval_configuration().execution_settings.question_set

    with pytest.raises(ValueError, match="historical definition"):
        await _retrieve_champion_questions(job, _pinned_settings(questions))


async def test_question_search_accepts_private_policy_without_catalog_lookup():
    private = ChunkingPolicy(
        policy_id="private_document",
        version="v1",
        strategy="document",
        tokenizer="cl100k_base",
        max_tokens=300,
        overlap_tokens=20,
    )
    job = _Job()
    job.chunking_policy = private.model_dump(mode="json")
    questions = load_retrieval_configuration().execution_settings.question_set

    rankings, search = await _retrieve_champion_questions(
        job, _pinned_settings(questions, chunking=private)
    )

    assert rankings[0].pooled[0].chunk.chunk_id == "chunk-a"
    assert search.calls[0]["chunking_policy"] == private


async def test_hybrid_fixed_queries_use_the_authorized_scope_and_both_method_ranks():
    class HybridSearch(_Embeddings):
        async def keyword_search_selected(self, **kwargs):
            self.keyword_request = kwargs
            return [_result("keyword", score=100), _result("shared", score=0.01)]

    questions = QuestionSet.model_validate(
        {
            "set_id": "hybrid",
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
                            "keyword_query": "net sales",
                            "result_limit": 2,
                            "filters": {"form_type": "10-K"},
                        }
                    ],
                }
            ],
        }
    )
    settings = _pinned_settings(questions, hybrid=True)
    search = HybridSearch([_result("semantic"), _result("shared")])
    adapter = _Adapter()
    service = SecFilingRetrievalService(_Jobs(_Job()), search, adapter)
    with pytest.raises(PermissionError):
        await service.retrieve_question_set_for_research_job(
            RESEARCH_JOB_ID,
            UUID(int=99),
            settings,
            expected_processing_job_id=JOB_ID,
        )
    with pytest.raises(ValueError, match="scope changed"):
        await service.retrieve_question_set_for_research_job(
            RESEARCH_JOB_ID,
            USER_ID,
            settings,
            expected_processing_job_id=UUID(int=99),
        )
    assert adapter.calls == []
    assert search.calls == []
    ranking = (
        await service.retrieve_question_set_for_research_job(
            RESEARCH_JOB_ID,
            USER_ID,
            settings,
            expected_processing_job_id=JOB_ID,
        )
    )[0]

    assert [(query.query_id, query.search_method) for query in ranking.queries] == [
        ("revenue", "semantic"),
        ("revenue", "keyword"),
    ]
    assert [item.chunk.chunk_id for item in ranking.pooled] == [
        "shared",
        "keyword",
        "semantic",
    ]
    assert search.keyword_request["query_text"] == "net sales"
    for key in (
        "processing_job_id",
        "chunking_policy",
        "embedding_policy",
        "top_k",
        "filters",
    ):
        assert search.keyword_request[key] == search.calls[0][key]


async def test_research_job_fixed_queries_pool_with_rrf():
    class Adapter:
        async def embed(self, texts, *, policy):
            return [[1.0 if texts[0] == "revenue" else 2.0, 0.0, 0.0]]

    class Search:
        def __init__(self):
            self.calls = []

        async def similarity_search_selected(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["query_embedding"][0] == 1.0:
                return [_result("a"), _result("b")]
            return [_result("b"), _result("c")]

    questions = QuestionSet.model_validate(
        {
            "set_id": "sec-test",
            "version": "v1",
            "questions": [
                {
                    "question_id": "business",
                    "category": "business",
                    "research_question": "How is revenue changing?",
                    "queries": [
                        {
                            "question_id": "business",
                            "query_id": "revenue",
                            "query": "revenue",
                            "result_limit": 2,
                        },
                        {
                            "question_id": "business",
                            "query_id": "margin",
                            "query": "margin",
                            "result_limit": 2,
                        },
                    ],
                }
            ],
        }
    )
    search = Search()
    service = SecFilingRetrievalService(_Jobs(_Job()), search, Adapter())

    rankings = await service.retrieve_question_set_for_research_job(
        RESEARCH_JOB_ID,
        USER_ID,
        _pinned_settings(questions),
        expected_processing_job_id=JOB_ID,
    )

    assert [item.chunk.chunk_id for item in rankings[0].pooled] == ["b", "a", "c"]
    assert rankings[0].pooled[0].rrf_score == 1 / (RRF_K + 2) + 1 / (RRF_K + 1)
    assert [call["top_k"] for call in search.calls] == [2, 2]
    assert all(call["processing_job_id"] == JOB_ID for call in search.calls)


@pytest.mark.parametrize("hybrid", [True, False])
async def test_configured_retrieval_preserves_snapshot_limits_and_nondefault_fusion(
    hybrid,
):
    configuration = load_retrieval_configuration()
    payload = configuration.execution_settings.model_dump(mode="json")
    payload["retrieval_policy"]["rrf_k"] = 1
    payload["keyword_policy"]["enabled"] = hybrid
    settings = type(configuration.execution_settings).model_validate(payload)
    job = _Job()
    job.chunking_policy = settings.chunking_policy.model_dump(mode="json")
    job.embedding_policy = settings.embedding_policy.model_dump(mode="json")

    class Search(_Embeddings):
        async def keyword_search_selected(self, **kwargs):
            self.keyword_request = kwargs
            return [_result("b")]

    search = Search([_result("a")])
    service = SecFilingRetrievalService(_Jobs(job), search, _Adapter())
    rankings = await service.retrieve_question_set_for_research_job(
        RESEARCH_JOB_ID,
        USER_ID,
        settings,
        expected_processing_job_id=JOB_ID,
    )
    assert rankings[0].pooled[0].rrf_score == pytest.approx(
        0.5 * len(settings.question_set.questions[0].queries)
    )
    assert len(rankings[0].queries) == len(
        settings.question_set.questions[0].queries
    ) * (2 if hybrid else 1)
    assert all(call["top_k"] == 5 for call in search.calls)
    assert search.calls[0]["chunking_policy"] == settings.chunking_policy
    if hybrid:
        assert search.keyword_request["top_k"] == 5

    job.embedding_policy = POLICY.model_dump(mode="json")
    with pytest.raises(ValueError, match="configuration"):
        await service.retrieve_question_set_for_research_job(
            RESEARCH_JOB_ID,
            USER_ID,
            settings,
            expected_processing_job_id=JOB_ID,
        )


async def test_configured_search_rechecks_scope_before_keyword_method():
    settings = load_retrieval_configuration().execution_settings
    job = _Job()
    job.chunking_policy = settings.chunking_policy.model_dump(mode="json")
    job.embedding_policy = settings.embedding_policy.model_dump(mode="json")

    class Search(_Embeddings):
        async def similarity_search_selected(self, **kwargs):
            job.id = UUID(int=99)
            return []

        async def keyword_search_selected(self, **kwargs):
            pytest.fail("Keyword search ran after the processing scope changed")

    with pytest.raises(ValueError, match="scope changed"):
        await SecFilingRetrievalService(
            _Jobs(job), Search(), _Adapter()
        ).retrieve_question_set_for_research_job(
            RESEARCH_JOB_ID,
            USER_ID,
            settings,
            expected_processing_job_id=JOB_ID,
        )


async def test_configured_search_revalidates_unsupported_settings_before_embedding():
    from app.services.research_jobs.sec_evidence.retrieval_configuration import Policy

    settings = load_retrieval_configuration().execution_settings.model_copy(
        update={"query_policy": Policy(policy_id="generated", version="v1")}
    )
    adapter = _Adapter()
    with pytest.raises(ValueError, match="Unsupported query"):
        await SecFilingRetrievalService(
            _Jobs(_Job()), _Embeddings(), adapter
        ).retrieve_question_set_for_research_job(
            RESEARCH_JOB_ID,
            USER_ID,
            settings,
            expected_processing_job_id=JOB_ID,
        )
    assert adapter.calls == []
