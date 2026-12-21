"""Prepared scenario retrieval and reciprocal-rank pooling."""

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from uuid import UUID

import pytest

from evaluation.sec_retrieval.contracts import (
    KeywordSearchPolicy,
    RetrievalScenario,
)
from evaluation.sec_retrieval.preparation import (
    PreparedRetrievalScenario,
)
from evaluation.sec_retrieval.retrieval import (
    retrieve_prepared_questions,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    EvidenceQueryOutcome,
    PublishedEvidencePacket,
    SecFilingRetrievalService,
    pool_question,
    select_question_evidence,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from app.services.documents.regulatory_filings import policies
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)

OPERATION = UUID(int=1)


def prepared():
    scenario = RetrievalScenario.model_validate(
        {
            "scenario_id": "s",
            "version": "v1",
            "document_set_id": "d",
            "chunking_policy": policies.resolve_chunking_policy(
                policy_id="sec_document", version="v27"
            ).model_dump(mode="json"),
            "embedding_policy": {
                "policy_id": "sentence_transformers",
                "version": "v1",
                "model": "model",
                "model_revision": "a" * 40,
                "embedding_dimension": 2,
                "normalization": True,
            },
            "query_policy": {"policy_id": "fixed", "version": "v1"},
            "retrieval_policy": {"policy_id": "rrf", "version": "v1", "rrf_k": 60},
        }
    )
    embedding = policies.EmbeddingPolicy(
        policy_id="sentence_transformers",
        version="v1",
        model="model",
        model_revision="a" * 40,
        embedding_dimension=2,
        normalization=True,
    )
    return PreparedRetrievalScenario(
        scenario,
        (7,),
        (OPERATION,),
        embedding,
    )


def questions():
    return QuestionSet.model_validate(
        {
            "set_id": "set",
            "version": "v1",
            "questions": [
                {
                    "question_id": "q",
                    "category": "business",
                    "research_question": "Why?",
                    "queries": [
                        {
                            "question_id": "q",
                            "query_id": "first",
                            "query": "one",
                            "result_limit": 2,
                            "filters": {"form_type": "10-K"},
                        },
                        {
                            "question_id": "q",
                            "query_id": "second",
                            "query": "two",
                            "result_limit": 2,
                        },
                    ],
                }
            ],
        }
    )


def chunk(chunk_id, score):
    return policies.RetrievedChunk(
        chunk_id=chunk_id,
        content="text",
        score=score,
        document_id=7,
        filing_section=policies.FilingSection.BUSINESS,
        section_heading="Business",
        source_anchor="item-1",
        source_url="https://example.test/filing",
        cik="123",
        accession_number="0000000123-25-000001",
        document_name="filing.htm",
        form_type="10-K",
        filing_date=date(2025, 1, 1),
        operation_id=OPERATION,
        document_sha256="a" * 64,
        chunking_policy_id="sec_document",
        chunking_policy_version="v1",
        embedding_policy_id="sentence_transformers",
        embedding_policy_version="v1",
        embedding_model="model",
        embedding_model_revision="a" * 40,
        section_path="item_1",
        start_offset=0,
        end_offset=4,
        chunk_index=0,
    )


class Adapter:
    async def embed(self, texts, *, policy):
        return [[1.0, 0.0]] if texts == ["one"] else [[0.0, 1.0]]


class Search:
    def __init__(self):
        self.calls = []
        self.outside = None

    async def similarity_search_prepared(self, **kwargs):
        self.calls.append(kwargs)
        if self.outside is not None:
            return [self.outside]
        return (
            [chunk("b", 0.99), chunk("a", 0.1)]
            if kwargs["query_embedding"] == [1.0, 0.0]
            else [chunk("a", 0.9), chunk("c", 0.8)]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword_enabled", [None, False, True])
async def test_configuration_matches_research_job_fused_order_and_packet_selection(
    keyword_enabled,
):
    scope = prepared()
    settings_payload = {
        **{
            key: value
            for key, value in scope.scenario.model_dump(mode="json").items()
            if key.endswith("_policy")
        },
        "question_set": questions(),
        "keyword_policy": None
        if keyword_enabled is None
        else {"enabled": keyword_enabled, "version": "v2"},
        "evidence_selection": {"k": 2},
    }
    settings_payload["retrieval_policy"]["rrf_k"] = 17
    settings_payload["embedding_policy"]["version"] = "parity-v1"
    configuration = SecRetrievalConfiguration.model_validate(
        {
            "configuration_id": "parity",
            "version": "v1",
            "execution_settings": settings_payload,
        }
    )
    settings = configuration.execution_settings
    scenario = scope.scenario.model_copy(
        update={
            "keyword_policy": settings.keyword_policy,
            "retrieval_policy": settings.retrieval_policy,
            "embedding_policy": settings.embedding_policy,
        }
    )
    scope = replace(
        scope, scenario=scenario, embedding_policy=settings.embedding_policy
    )

    class IdenticalSearch(Search):
        async def similarity_search_prepared(self, **kwargs):
            return [
                item.model_copy(update={"embedding_policy_version": "parity-v1"})
                for item in await super().similarity_search_prepared(**kwargs)
            ]

        async def similarity_search_selected(self, **kwargs):
            return await self.similarity_search_prepared(**kwargs)

        async def keyword_search_prepared(self, **kwargs):
            return [
                chunk(key, 100.0).model_copy(
                    update={"embedding_policy_version": "parity-v1"}
                )
                for key in (("b", "d") if kwargs["query_text"] == "one" else ("c", "d"))
            ]

        async def keyword_search_selected(self, **kwargs):
            return await self.keyword_search_prepared(**kwargs)

    search = IdenticalSearch()
    job = SimpleNamespace(
        id=UUID(int=2),
        status="completed",
        chunking_policy=settings.chunking_policy.model_dump(mode="json"),
        embedding_policy=settings.embedding_policy.model_dump(mode="json"),
    )

    class Jobs:
        async def retrieval_document_ids_for_research_job(
            self, research_job_id, user_id
        ):
            return None

        async def get_for_research_job(self, research_job_id, user_id):
            return job

    evaluation_rankings = await retrieve_prepared_questions(
        scope, settings.question_set, search=search, embedding_adapter=Adapter()
    )
    research_rankings = await SecFilingRetrievalService(
        Jobs(), search, Adapter()
    ).retrieve_question_set_for_research_job(
        UUID(int=3),
        UUID(int=4),
        settings,
        expected_processing_job_id=job.id,
    )
    packet = PublishedEvidencePacket(
        id=UUID(int=5),
        research_job_id=UUID(int=3),
        processing_job_id=job.id,
        question_set=settings.question_set,
        query_outcomes=tuple(
            EvidenceQueryOutcome(query.query_id, query.results, query.search_method)
            for ranking in research_rankings
            for query in ranking.queries
        ),
        retrieval_policy_id=settings.packet_policy,
        rrf_k=settings.retrieval_policy.rrf_k,
        configuration_execution_digest=configuration.execution_digest,
        evidence_selection=settings.evidence_selection,
    )
    assert evaluation_rankings == research_rankings == packet.question_rankings
    assert [item.chunk.chunk_id for item in evaluation_rankings[0].pooled] == (
        ["b", "a", "c", "d"] if keyword_enabled else ["a", "b", "c"]
    )
    selected = select_question_evidence(
        evaluation_rankings[0], k=settings.evidence_selection.k
    )
    assert selected == packet.selected_evidence["q"]
    assert [item.chunk.chunk_id for item in selected] == (
        ["b", "a"] if keyword_enabled else ["a", "b"]
    )


@pytest.mark.asyncio
async def test_fixed_queries_keep_provenance_and_pool_by_rank_deterministically():
    search = Search()
    first = await retrieve_prepared_questions(
        prepared(), questions(), search=search, embedding_adapter=Adapter()
    )
    second = await retrieve_prepared_questions(
        prepared(), questions(), search=search, embedding_adapter=Adapter()
    )
    assert first == second
    assert [query.query_id for query in first[0].queries] == ["first", "second"]
    assert [(query.query_id, query.search_method) for query in first[0].queries] == [
        ("first", "semantic"),
        ("second", "semantic"),
    ]
    assert [item.chunk.chunk_id for item in first[0].pooled] == ["a", "b", "c"]
    assert first[0].queries[0].results[0].score == 0.99
    assert search.calls[0]["document_ids"] == (7,)
    assert search.calls[0]["operation_ids"] == (OPERATION,)
    assert search.calls[0]["embedding_policy"] == prepared().embedding_policy
    assert search.calls[0]["filters"].form_type == "10-K"
    assert [call["top_k"] for call in search.calls[:2]] == [2, 2]


@pytest.mark.asyncio
async def test_evidence_selection_cuts_fused_hybrid_results_without_changing_search_limits():
    """Select eight unique citations after all five-result method lists are fused."""
    payload = questions().model_dump(mode="json", exclude={"content_digest"})
    for query in payload["questions"][0]["queries"]:
        query["result_limit"] = 5
    fixed_questions = QuestionSet.model_validate(payload)

    class FiveResultSearch(Search):
        async def similarity_search_prepared(self, **kwargs):
            """Return five semantic citations per fixed query."""
            self.calls.append(kwargs)
            ids = (
                ("a", "b", "c", "d", "e")
                if kwargs["query_embedding"] == [1.0, 0.0]
                else ("a", "f", "g", "h", "i")
            )
            return [chunk(chunk_id, 0.9) for chunk_id in ids]

        async def keyword_search_prepared(self, **kwargs):
            """Return five keyword citations with an overlapping leading chunk."""
            self.calls.append(kwargs)
            ids = (
                ("a", "j", "k", "l", "m")
                if kwargs["query_text"] == "one"
                else ("a", "n", "o", "p", "q")
            )
            return [chunk(chunk_id, 1000.0) for chunk_id in ids]

    scope = prepared()
    scope = replace(
        scope,
        scenario=scope.scenario.model_copy(
            update={"keyword_policy": KeywordSearchPolicy()}
        ),
    )
    search = FiveResultSearch()
    ranking = (
        await retrieve_prepared_questions(
            scope, fixed_questions, search=search, embedding_adapter=Adapter()
        )
    )[0]

    selected = select_question_evidence(ranking, k=8)
    assert [item.chunk.chunk_id for item in selected] == [
        "a",
        "b",
        "f",
        "j",
        "n",
        "c",
        "g",
        "k",
    ]
    assert len(ranking.pooled) == 17
    assert [len(query.results) for query in ranking.queries] == [5, 5, 5, 5]
    assert [call["top_k"] for call in search.calls] == [5, 5, 5, 5]
    assert selected[0].chunk == chunk("a", 0.9)
    assert selected[0].rrf_score == pytest.approx(4 / 61)
    assert select_question_evidence(ranking, k=3) == selected[:3]
    assert select_question_evidence(ranking, k=30) == ranking.pooled


@pytest.mark.parametrize("k", [0, -1, True, 1.5])
def test_evidence_selection_requires_a_positive_integer_cutoff(k):
    """Reject invalid cutoffs even for a successful empty question."""
    with pytest.raises(ValueError, match="positive integer"):
        select_question_evidence(pool_question("empty", ()), k=k)


@pytest.mark.asyncio
async def test_hybrid_queries_fuse_separate_method_ranks_and_accept_empty_matches():
    """Verify RRF uses method ranks and keyword text excludes embedding prefixes."""

    class PrefixedAdapter:
        def __init__(self):
            """Initialize captured semantic query texts."""
            self.texts = []

        async def embed(self, texts, *, policy):
            """Record prefixed query text and return a deterministic query vector.

            Args:
                texts: Prefixed semantic text supplied by fixed-query retrieval.
                policy: Embedding policy required by the adapter contract.

            Returns:
                One vector selecting the first or second semantic result list.
            """
            self.texts.extend(texts)
            return [[1.0, 0.0]] if texts == ["query: one"] else [[0.0, 1.0]]

    class HybridSearch(Search):
        def __init__(self):
            """Initialize captured semantic and keyword search requests."""
            super().__init__()
            self.keyword_calls = []

        async def keyword_search_prepared(self, **kwargs):
            """Return keyword ranks with deliberately incomparable raw scores.

            Args:
                **kwargs: Prepared scope, raw query text, filters, and result limit.

            Returns:
                Two citations for the first query and no matches for the second.
            """
            self.keyword_calls.append(kwargs)
            return (
                [chunk("d", 1000.0), chunk("a", 0.01)]
                if kwargs["query_text"] == "one"
                else []
            )

    scope = prepared()
    scope = replace(
        scope,
        embedding_policy=scope.embedding_policy.model_copy(
            update={"query_prefix": "query: "}
        ),
        scenario=scope.scenario.model_copy(
            update={"keyword_policy": KeywordSearchPolicy()}
        ),
    )
    search = HybridSearch()
    adapter = PrefixedAdapter()
    ranking = (
        await retrieve_prepared_questions(
            scope, questions(), search=search, embedding_adapter=adapter
        )
    )[0]

    assert [(query.query_id, query.search_method) for query in ranking.queries] == [
        ("first", "semantic"),
        ("first", "keyword"),
        ("second", "semantic"),
        ("second", "keyword"),
    ]
    assert ranking.queries[-1].results == ()
    assert [result.chunk.chunk_id for result in ranking.pooled] == ["a", "b", "d", "c"]
    assert ranking.pooled[0].rrf_score == pytest.approx(1 / 61 + 2 / 62)
    assert ranking.pooled[1].rrf_score == ranking.pooled[2].rrf_score == 1 / 61
    assert [call["query_text"] for call in search.keyword_calls] == ["one", "two"]
    assert adapter.texts == ["query: one", "query: two"]
    for semantic, keyword in zip(search.calls, search.keyword_calls, strict=True):
        assert keyword["text_search_config"] == "english"
        for name in (
            "document_ids",
            "operation_ids",
            "embedding_policy",
            "filters",
            "top_k",
        ):
            assert keyword[name] == semantic[name]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "keyword_wording", ["net sales", ("net sales", "commercial paper")]
)
async def test_curated_keyword_wording_keeps_each_fixed_query_scope_and_budget(
    keyword_wording,
):
    """Curated and fallback wording retain distinct filters, limits, and ranks."""
    payload = questions().model_dump(mode="json", exclude={"content_digest"})
    first, second = payload["questions"][0]["queries"]
    first["keyword_query"] = keyword_wording
    second["result_limit"] = 1
    second["filters"] = {"form_type": "10-Q"}
    curated = QuestionSet.model_validate(payload)

    class PrefixedAdapter:
        async def embed(self, texts, *, policy):
            """Select deterministic vectors from the unchanged semantic wording."""
            assert texts in (["query: one"], ["query: two"])
            return [[1.0, 0.0]] if texts == ["query: one"] else [[0.0, 1.0]]

    class CuratedSearch:
        async def similarity_search_prepared(self, **kwargs):
            """Return scoped semantic citations for the two fixed queries."""
            if kwargs["query_embedding"] == [1.0, 0.0]:
                assert kwargs["filters"].form_type == "10-K"
                assert kwargs["top_k"] == 2
                return [chunk("b", 0.99), chunk("a", 0.1)]
            assert kwargs["filters"].form_type == "10-Q"
            assert kwargs["top_k"] == 1
            return [chunk("c", 0.8).model_copy(update={"form_type": "10-Q"})]

        async def keyword_search_prepared(self, **kwargs):
            """Return distinct results only for each query's expected wording."""
            assert kwargs["document_ids"] == (7,)
            assert kwargs["operation_ids"] == (OPERATION,)
            if kwargs["query_text"] == keyword_wording:
                assert kwargs["filters"].form_type == "10-K"
                assert kwargs["top_k"] == 2
                return [chunk("aa", 1000.0), chunk("a", 0.01)]
            assert kwargs["query_text"] == "two"
            assert kwargs["filters"].form_type == "10-Q"
            assert kwargs["top_k"] == 1
            return []

    scope = prepared()
    scope = replace(
        scope,
        embedding_policy=scope.embedding_policy.model_copy(
            update={"query_prefix": "query: "}
        ),
        scenario=scope.scenario.model_copy(
            update={
                "keyword_policy": KeywordSearchPolicy(
                    version="v2" if isinstance(keyword_wording, tuple) else "v1"
                )
            }
        ),
    )
    ranking = await retrieve_prepared_questions(
        scope, curated, search=CuratedSearch(), embedding_adapter=PrefixedAdapter()
    )
    repeated = await retrieve_prepared_questions(
        scope, curated, search=CuratedSearch(), embedding_adapter=PrefixedAdapter()
    )

    assert ranking == repeated
    assert [(query.query_id, query.search_method) for query in ranking[0].queries] == [
        ("first", "semantic"),
        ("first", "keyword"),
        ("second", "semantic"),
        ("second", "keyword"),
    ]
    assert [item.chunk.chunk_id for item in ranking[0].pooled] == ["a", "aa", "b", "c"]
    semantic_scope = replace(
        scope, scenario=scope.scenario.model_copy(update={"keyword_policy": None})
    )
    semantic = await retrieve_prepared_questions(
        semantic_scope,
        curated,
        search=CuratedSearch(),
        embedding_adapter=PrefixedAdapter(),
    )
    assert [item.chunk.chunk_id for item in semantic[0].pooled] == ["b", "c", "a"]
    assert [item.chunk.chunk_id for item in ranking[0].pooled[:3]] == ["a", "aa", "b"]


@pytest.mark.asyncio
async def test_disabled_keyword_policy_preserves_semantic_results():
    """Verify a disabled keyword policy preserves complete semantic rankings."""
    scope = prepared()
    disabled = replace(
        scope,
        scenario=scope.scenario.model_copy(
            update={"keyword_policy": KeywordSearchPolicy(enabled=False)}
        ),
    )
    assert await retrieve_prepared_questions(
        disabled, questions(), search=Search(), embedding_adapter=Adapter()
    ) == await retrieve_prepared_questions(
        scope, questions(), search=Search(), embedding_adapter=Adapter()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "results, message",
    [
        ([chunk("a", 1), chunk("b", 1), chunk("c", 1)], "fixed query limit"),
        ([chunk("a", 1), chunk("a", 1)], "duplicate chunk IDs"),
        (
            [chunk("a", 1).model_copy(update={"document_id": 8})],
            "outside prepared scope",
        ),
        (
            [chunk("a", 1).model_copy(update={"operation_id": UUID(int=2)})],
            "outside prepared scope",
        ),
        (
            [chunk("a", 1).model_copy(update={"embedding_model_revision": "b" * 40})],
            "outside prepared scope",
        ),
    ],
)
async def test_hybrid_search_rejects_invalid_keyword_results(results, message):
    """Verify invalid keyword citations fail at the prepared retrieval boundary.

    Args:
        results: Keyword citations violating scope, uniqueness, or the query limit.
        message: Expected validation-error detail for the supplied violation.
    """

    class InvalidSearch(Search):
        async def keyword_search_prepared(self, **kwargs):
            """Supply invalid citations to exercise retrieval validation.

            Args:
                **kwargs: Prepared keyword request accepted by the fake repository.

            Returns:
                The invalid result list selected by the test case.
            """
            return results

    scope = prepared()
    scope = replace(
        scope,
        scenario=scope.scenario.model_copy(
            update={"keyword_policy": KeywordSearchPolicy()}
        ),
    )
    with pytest.raises(ValueError, match=message):
        await retrieve_prepared_questions(
            scope, questions(), search=InvalidSearch(), embedding_adapter=Adapter()
        )


@pytest.mark.asyncio
async def test_fixed_queries_apply_embedding_policy_query_prefix():
    class RecordingAdapter:
        def __init__(self):
            self.texts = []

        async def embed(self, texts, *, policy):
            self.texts.extend(texts)
            return [[1.0, 0.0]]

    class EmptySearch:
        async def similarity_search_prepared(self, **kwargs):
            return []

    scope = prepared()
    scope = replace(
        scope,
        embedding_policy=scope.embedding_policy.model_copy(
            update={"query_prefix": "Instruction: "}
        ),
    )
    adapter = RecordingAdapter()

    await retrieve_prepared_questions(
        scope, questions(), search=EmptySearch(), embedding_adapter=adapter
    )

    assert adapter.texts == ["Instruction: one", "Instruction: two"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outside",
    [
        lambda c: c.model_copy(update={"document_id": 8}),
        lambda c: c.model_copy(update={"operation_id": UUID(int=2)}),
        lambda c: c.model_copy(update={"embedding_model_revision": "b" * 40}),
    ],
)
async def test_rejects_results_outside_prepared_scope(outside):
    search = Search()
    search.outside = outside(chunk("x", 0.9))
    with pytest.raises(ValueError, match="outside prepared scope"):
        await retrieve_prepared_questions(
            prepared(), questions(), search=search, embedding_adapter=Adapter()
        )


@pytest.mark.asyncio
async def test_persistence_restricts_candidates_before_vector_ranking():
    class Result:
        def all(self):
            return []

    class Session:
        def __init__(self):
            self.statement = None

        async def execute(self, statement):
            self.statement = statement
            return Result()

    session = Session()
    repository = RegulatoryFilingChunkEmbeddingRepository(session)
    scope = prepared()
    assert (
        await repository.similarity_search_prepared(
            document_ids=scope.document_ids,
            operation_ids=scope.chunking_operation_ids,
            query_embedding=[1.0, 0.0],
            embedding_policy=scope.embedding_policy,
            top_k=2,
            filters=policies.RetrievalFilters(form_type="10-K"),
        )
        == []
    )
    sql = str(session.statement)
    parameters = tuple(session.statement.compile().params.values())
    assert "sec_filing_documents.id IN" in sql
    assert "regulatory_filing_chunking_operations.id IN" in sql
    assert "embedding_status" in sql
    assert "embedding_policy_id" in sql
    assert "embedding_policy_version" in sql
    assert "embedding_model_revision" in sql
    assert "embedding_dimension" in sql
    assert "embedding_normalization" in sql
    assert "form_type" in sql
    assert list(scope.document_ids) in parameters
    assert list(scope.chunking_operation_ids) in parameters
