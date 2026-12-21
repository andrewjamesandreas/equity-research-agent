"""Owned SEC retrieval, RRF pooling and the SEC Evidence Packet contract."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import cached_property, partial
from typing import Protocol
from uuid import UUID

from tiktoken import list_encoding_names

from app.services.documents import contracts
from app.services.documents.regulatory_filings import policies
from app.services.research_jobs.sec_evidence.questions import FixedQuery, QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    RRF_POLICY_ID,
    RRF_POLICY_VERSION,
    EvidenceSelection,
    RetrievalExecutionSettings,
    SearchMethod,
    SecEvidenceRetrievalPolicy,
)

RRF_K = 60


class ProcessingJobScope(Protocol):
    """The durable processing-job fields required to authorize retrieval."""

    id: UUID
    chunking_policy: dict
    embedding_policy: dict

    @property
    def status(self) -> str:
        """Return the durable processing-job lifecycle status."""
        ...


class ProcessingJobReader(Protocol):
    """Authorization and immutable Selected Filing Set boundary."""

    async def get_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> ProcessingJobScope | None:
        """Resolve the SEC job linked to an owned ResearchJob.

        Args:
            research_job_id: ResearchJob whose linked SEC job is requested.
            user_id: User who must own that ResearchJob.

        Returns:
            The linked job, or ``None`` when ownership or linkage fails.
        """
        ...

    async def retrieval_document_ids_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> tuple[int, ...] | None:
        """Read a required saved retrieval subset; None preserves legacy selection.

        Args:
            research_job_id: ResearchJob whose immutable retrieval pin is needed.
            user_id: User who must own that ResearchJob.

        Returns:
            Saved document IDs, or None for historical full-set retrieval.
        """
        ...


class SelectedFilingSetChunkSearch(Protocol):
    """Search cited chunks within exactly one Selected Filing Set."""

    async def keyword_search_selected(
        self,
        *,
        processing_job_id: UUID,
        query_text: str | tuple[str, ...],
        chunking_policy: policies.ChunkingPolicy,
        embedding_policy: policies.EmbeddingPolicy,
        top_k: int,
        filters: policies.RetrievalFilters | None = None,
        document_ids: tuple[int, ...] | None = None,
    ) -> list[policies.RetrievedChunk]:
        """Rank English full-text matches with semantic selected-set eligibility.

        Args:
            processing_job_id: SEC job defining the broader prepared selection.
            query_text: Fixed keyword wording or supported alternatives.
            chunking_policy: Pinned representation required for eligible chunks.
            embedding_policy: Pinned embedding identity required for eligibility.
            top_k: Maximum ranked chunks returned.
            filters: Optional narrowing applied before ranking.
            document_ids: Saved retrieval subset; None uses the entire selection.

        Returns:
            Ranked chunks with complete SEC citation provenance.
        """
        ...

    async def similarity_search_selected(
        self,
        *,
        processing_job_id: UUID,
        query_embedding: Sequence[float],
        chunking_policy: policies.ChunkingPolicy,
        embedding_policy: policies.EmbeddingPolicy,
        top_k: int,
        filters: policies.RetrievalFilters | None = None,
        document_ids: tuple[int, ...] | None = None,
    ) -> list[policies.RetrievedChunk]:
        """Rank cited chunks inside exactly one Selected Filing Set.

        Args:
            processing_job_id: SEC job defining the selected scope.
            query_embedding: Vector encoded under the pinned embedding policy.
            chunking_policy: Pinned chunking policy for eligible chunks.
            embedding_policy: Pinned embedding policy for eligible vectors.
            top_k: Maximum candidate chunks to return.
            filters: Optional narrowing within the selected set.
            document_ids: Saved retrieval subset; None uses the entire selection.

        Returns:
            Ranked chunks with complete citation provenance.
        """
        ...


@dataclass(frozen=True, slots=True)
class EvidenceQueryOutcome:
    """One search method's ranked results for a fixed query.

    An empty result tuple is a successful search.

    Raises:
        ValueError: The results repeat a chunk ID.
    """

    query_id: str
    results: tuple[policies.RetrievedChunk, ...]
    search_method: SearchMethod = SearchMethod.SEMANTIC

    def __post_init__(self) -> None:
        if len({result.chunk_id for result in self.results}) != len(self.results):
            raise ValueError("Search returned duplicate chunk IDs")


@dataclass(frozen=True, slots=True)
class PooledChunk:
    chunk: policies.RetrievedChunk
    rrf_score: float


@dataclass(frozen=True, slots=True)
class QuestionRanking:
    question_id: str
    queries: tuple[EvidenceQueryOutcome, ...]
    pooled: tuple[PooledChunk, ...]


@dataclass(frozen=True, slots=True)
class _PinnedScope:
    """The owned ResearchJob, its pinned SEC job, and the settings to search with."""

    research_job_id: UUID
    user_id: UUID
    processing_job_id: UUID
    settings: RetrievalExecutionSettings


class SecFilingRetrievalService:
    """Run a pinned Question Set only within an owned ResearchJob's SEC scope.

    Each fixed query uses cosine similarity with stable chunk-ID ties. Hybrid
    retrieval adds English full-text ranks in the same scope. Fixed-query and
    method ranks are pooled per question by reciprocal rank fusion. The scope
    is checked again before every search, so a changed link stops the run.
    """

    def __init__(
        self,
        job_reader: ProcessingJobReader,
        embedding_search: SelectedFilingSetChunkSearch,
        embedding_adapter: contracts.EmbeddingAdapter,
    ) -> None:
        """Bind ownership lookup, selected-set search, and query embedding.

        Args:
            job_reader: Resolves the ResearchJob's SEC job and saved scope.
            embedding_search: Searches chunks inside one Selected Filing Set.
            embedding_adapter: Embeds queries under the job's pinned policy.
        """
        self._job_reader = job_reader
        self._embedding_search = embedding_search
        self._embedding_adapter = embedding_adapter

    async def retrieve_question_set_for_research_job(
        self,
        research_job_id: UUID,
        user_id: UUID,
        execution_settings: RetrievalExecutionSettings,
        *,
        expected_processing_job_id: UUID,
    ) -> tuple[QuestionRanking, ...]:
        """Run pinned fixed searches within an owned ResearchJob's SEC scope.

        Args:
            research_job_id: ResearchJob whose Selected Filing Set is searched.
            user_id: User who must own that ResearchJob.
            execution_settings: Pinned settings defining the Question Set,
                search methods, and fusion, and requiring exact prepared
                representations.
            expected_processing_job_id: Assertion of the caller's pinned SEC job.

        Returns:
            Separate method ranks pooled by RRF for each research question.

        Raises:
            PermissionError: The user cannot access the ResearchJob's SEC job.
            ValueError: Scope, policy, or fixed-query results are invalid.
        """
        settings = RetrievalExecutionSettings.model_validate(
            execution_settings.model_dump(mode="json")
        )
        scope = _PinnedScope(
            research_job_id, user_id, expected_processing_job_id, settings
        )
        await self._require_pinned_scope(scope)
        document_ids = await self._job_reader.retrieval_document_ids_for_research_job(
            research_job_id, user_id
        )
        hybrid = settings.packet_policy is SecEvidenceRetrievalPolicy.HYBRID
        return await retrieve_fixed_questions(
            settings.question_set,
            embedding_policy=settings.embedding_policy,
            embedding_adapter=self._embedding_adapter,
            search=partial(self._semantic_search, scope, document_ids),
            rrf_k=settings.retrieval_policy.rrf_k,
            keyword_search=(
                partial(self._keyword_search, scope, document_ids) if hybrid else None
            ),
        )

    async def _require_pinned_scope(self, scope: _PinnedScope) -> None:
        """Raise unless the ResearchJob still links the completed, pinned SEC job.

        Raises:
            PermissionError: The user cannot access the ResearchJob's SEC job.
            ValueError: The link changed, the job is incomplete, or its prepared
                policies differ from the pinned settings.
        """
        job = await self._job_reader.get_for_research_job(
            scope.research_job_id, scope.user_id
        )
        if job is None:
            raise PermissionError("An authorized ResearchJob SEC job is required")
        if job.id != scope.processing_job_id:
            raise ValueError("ResearchJob SEC scope changed during packet execution")
        if job.status != "completed":
            raise ValueError("SEC Filing Processing Job must be completed")
        if _prepared_policies(job) != (
            scope.settings.chunking_policy,
            scope.settings.embedding_policy,
        ):
            raise ValueError("Prepared policies differ from pinned configuration")

    async def _semantic_search(
        self,
        scope: _PinnedScope,
        document_ids: tuple[int, ...] | None,
        vector: list[float],
        top_k: int,
        filters: policies.RetrievalFilters,
    ) -> list[policies.RetrievedChunk]:
        await self._require_pinned_scope(scope)
        return await self._embedding_search.similarity_search_selected(
            processing_job_id=scope.processing_job_id,
            query_embedding=vector,
            chunking_policy=scope.settings.chunking_policy,
            embedding_policy=scope.settings.embedding_policy,
            top_k=top_k,
            filters=filters,
            document_ids=document_ids,
        )

    async def _keyword_search(
        self,
        scope: _PinnedScope,
        document_ids: tuple[int, ...] | None,
        query_text: str | tuple[str, ...],
        top_k: int,
        filters: policies.RetrievalFilters,
    ) -> list[policies.RetrievedChunk]:
        await self._require_pinned_scope(scope)
        return await self._embedding_search.keyword_search_selected(
            processing_job_id=scope.processing_job_id,
            query_text=query_text,
            chunking_policy=scope.settings.chunking_policy,
            embedding_policy=scope.settings.embedding_policy,
            top_k=top_k,
            filters=filters,
            document_ids=document_ids,
        )


def _prepared_policies(
    job: ProcessingJobScope,
) -> tuple[policies.ChunkingPolicy, policies.EmbeddingPolicy]:
    """Resolve and validate the job's immutable retrieval policies.

    Raises:
        ValueError: A pinned policy is unsupported or incompatible.
    """
    chunking = policies.ChunkingPolicy.model_validate(job.chunking_policy)
    embedding = policies.EmbeddingPolicy.model_validate(job.embedding_policy)
    policies.validate_historical_policy_definitions(chunking, embedding)
    if chunking.tokenizer not in list_encoding_names():
        raise ValueError("Unsupported chunking tokenizer")
    return chunking, embedding


ChunkSearch = Callable[
    [list[float], int, policies.RetrievalFilters],
    Awaitable[list[policies.RetrievedChunk]],
]
KeywordChunkSearch = Callable[
    [str | tuple[str, ...], int, policies.RetrievalFilters],
    Awaitable[list[policies.RetrievedChunk]],
]


async def retrieve_fixed_questions(
    question_set: QuestionSet,
    *,
    embedding_policy: policies.EmbeddingPolicy,
    embedding_adapter: contracts.EmbeddingAdapter,
    search: ChunkSearch,
    rrf_k: int = RRF_K,
    keyword_search: KeywordChunkSearch | None = None,
) -> tuple[QuestionRanking, ...]:
    """Run fixed queries against a caller-authorized scope and pool per question.

    The caller owns authorization and candidate-scope validation. Search must
    apply filters before ranking and return cited chunks in rank order. An
    optional keyword search uses curated wording when supplied, otherwise the
    original fixed-query text. A tuple supplies alternative wordings to one
    keyword search, sharing its result limit and fusion contribution.
    It retains the query's filters and limit and
    contributes a separate result list to reciprocal rank fusion.

    Args:
        question_set: Versioned questions with fixed queries, filters, and limits.
        embedding_policy: Policy and query prefix used to embed semantic queries.
        embedding_adapter: Provider that returns one vector per fixed query.
        search: Semantic search within the caller-authorized candidate scope.
        rrf_k: Positive smoothing constant for reciprocal rank fusion.
        keyword_search: Optional keyword search within the same candidate scope.
            It receives keyword wording without an embedding prefix, the result
            limit, and filters.

    Returns:
        Per-question semantic and optional keyword rankings, with unique chunks
        pooled by reciprocal ranks and chunk-ID tie breaking.

    Raises:
        ValueError: If the RRF constant is nonpositive, embedding returns an
            unexpected number of vectors, or a method exceeds the query limit
            or returns duplicate chunk IDs within its result list.
    """
    _require_positive_rrf_k(rrf_k)
    rankings: list[QuestionRanking] = []
    for question in question_set.questions:
        query_rankings: list[EvidenceQueryOutcome] = []
        for query in question.queries:
            vectors = await embedding_adapter.embed(
                [embedding_policy.query_prefix + query.query],
                policy=embedding_policy,
            )
            if len(vectors) != 1:
                raise ValueError("Embedding adapter did not return one query vector")
            filters = policies.RetrievalFilters(
                accession_number=query.filters.accession_number,
                form_type=query.filters.form_type,
                filing_section=query.filters.filing_section,
            )
            results = await search(vectors[0], query.result_limit, filters)
            query_rankings.append(_query_ranking(query, results, SearchMethod.SEMANTIC))
            if keyword_search is not None:
                keyword_results = await keyword_search(
                    query.keyword_query
                    if query.keyword_query is not None
                    else query.query,
                    query.result_limit,
                    filters,
                )
                query_rankings.append(
                    _query_ranking(query, keyword_results, SearchMethod.KEYWORD)
                )
        rankings.append(
            pool_question(question.question_id, tuple(query_rankings), rrf_k=rrf_k)
        )
    return tuple(rankings)


def _require_positive_rrf_k(rrf_k: int) -> None:
    if rrf_k <= 0:
        raise ValueError("rrf_k must be positive")


def _query_ranking(
    query: FixedQuery, results: list[policies.RetrievedChunk], method: SearchMethod
) -> EvidenceQueryOutcome:
    """Rank one method's results, rejecting more than the fixed query limit."""
    if len(results) > query.result_limit:
        raise ValueError("Search returned more than the fixed query limit")
    return EvidenceQueryOutcome(query.query_id, tuple(results), method)


def pool_question(
    question_id: str, queries: tuple[EvidenceQueryOutcome, ...], *, rrf_k: int = RRF_K
) -> QuestionRanking:
    """Pool each unique cited chunk by reciprocal rank, breaking ties by ID."""
    _require_positive_rrf_k(rrf_k)
    scores: dict[str, float] = {}
    chunks: dict[str, policies.RetrievedChunk] = {}
    for query in queries:
        for rank, chunk in enumerate(query.results, start=1):
            chunks.setdefault(chunk.chunk_id, chunk)
            scores[chunk.chunk_id] = scores.get(chunk.chunk_id, 0.0) + 1 / (
                rrf_k + rank
            )
    pooled = tuple(
        PooledChunk(chunks[chunk_id], scores[chunk_id])
        for chunk_id in sorted(scores, key=lambda id: (-scores[id], id))
    )
    return QuestionRanking(question_id, queries, pooled)


def select_question_evidence(
    ranking: QuestionRanking, *, k: int
) -> tuple[PooledChunk, ...]:
    """Select the first K fused chunks for one question, preserving citations.

    Args:
        ranking: Complete deduplicated RRF ranking, including all method outcomes.
        k: Positive post-fusion cutoff, independent of per-query search limits
            and the RRF smoothing constant.

    Returns:
        Up to K existing pooled chunks in fused order; empty rankings stay empty.

    Raises:
        ValueError: K is not a positive integer.
    """
    if type(k) is not int or k <= 0:
        raise ValueError("Evidence selection K must be a positive integer")
    return ranking.pooled[:k]


@dataclass(frozen=True)
class PublishedEvidencePacket:
    """Complete, recovered extractive evidence for one Question Set run."""

    id: UUID
    research_job_id: UUID
    processing_job_id: UUID
    question_set: QuestionSet
    query_outcomes: tuple[EvidenceQueryOutcome, ...]
    retrieval_policy_id: str = RRF_POLICY_ID
    retrieval_policy_version: str = RRF_POLICY_VERSION
    rrf_k: int = RRF_K
    configuration_record_id: UUID | None = None
    configuration_execution_digest: str | None = None
    evidence_selection: EvidenceSelection | None = None
    retrieval_scope_id: UUID | None = None

    @property
    def selected_evidence(self) -> dict[str, tuple[PooledChunk, ...]]:
        """Return each question's first K fused citations from the packet's pin.

        Complete method outcomes and fused rankings remain available separately.

        Returns:
            Question IDs in snapshot order mapped to their selected pooled chunks.

        Raises:
            ValueError: The packet has no pinned selection K or RRF ranking.
        """
        if self.evidence_selection is None:
            raise ValueError("Packet has no pinned evidence selection configuration")
        return {
            ranking.question_id: select_question_evidence(
                ranking, k=self.evidence_selection.k
            )
            for ranking in self.question_rankings
        }

    @cached_property
    def question_rankings(self) -> tuple[QuestionRanking, ...]:
        """Reconstruct per-question RRF once for audit and evidence selection."""
        if self.retrieval_policy_version != RRF_POLICY_VERSION:
            raise ValueError("Packet was not produced by the RRF retrieval policy")
        policy = SecEvidenceRetrievalPolicy(self.retrieval_policy_id)
        outcomes = {
            (outcome.query_id, outcome.search_method): outcome
            for outcome in self.query_outcomes
        }
        return tuple(
            pool_question(
                question.question_id,
                tuple(
                    outcomes[query.query_id, method]
                    for query in question.queries
                    for method in policy.search_methods
                ),
                rrf_k=self.rrf_k,
            )
            for question in self.question_set.questions
        )
