"""Search a pinned SEC scenario through the shared fixed-query retrieval path."""

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from app.services.documents.contracts import EmbeddingAdapter
from evaluation.sec_retrieval.preparation import (
    PreparedRetrievalScenario,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    QuestionRanking,
    retrieve_fixed_questions,
)
from app.services.documents.regulatory_filings.policies import (
    EmbeddingPolicy,
    RetrievalFilters,
    RetrievedChunk,
)
from app.services.research_jobs.sec_evidence.questions import QuestionSet


class PreparedChunkSearch(Protocol):
    async def similarity_search_prepared(
        self,
        *,
        document_ids: tuple[int, ...],
        operation_ids: tuple[UUID, ...],
        query_embedding: Sequence[float],
        embedding_policy: EmbeddingPolicy,
        top_k: int,
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        """Return semantic citations within an exact prepared candidate scope.

        Args:
            document_ids: Pinned documents eligible for retrieval.
            operation_ids: Completed chunking operations eligible for retrieval.
            query_embedding: Query vector produced by the pinned embedding policy.
            embedding_policy: Exact completed embedding required for candidates.
            top_k: Maximum number of citations to return.
            filters: Provenance filters that narrow candidates before ranking.

        Returns:
            Citations ordered by cosine distance and then chunk ID.
        """
        ...

    async def keyword_search_prepared(
        self,
        *,
        document_ids: tuple[int, ...],
        operation_ids: tuple[UUID, ...],
        query_text: str | tuple[str, ...],
        embedding_policy: EmbeddingPolicy,
        top_k: int,
        text_search_config: str,
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        """Return keyword citations with the same eligibility as semantic search.

        Args:
            document_ids: Pinned documents eligible for retrieval.
            operation_ids: Completed chunking operations eligible for retrieval.
            query_text: Plain wording or OR alternatives, without an embedding prefix.
            embedding_policy: Exact completed embedding required for candidates.
            top_k: Maximum number of citations to return.
            text_search_config: Pinned PostgreSQL text-search configuration.
            filters: Provenance filters that narrow candidates before ranking.

        Returns:
            Citations ordered by descending text relevance and then chunk ID.
            No matches produce an empty list.
        """
        ...


async def retrieve_prepared_questions(
    prepared: PreparedRetrievalScenario,
    question_set: QuestionSet,
    *,
    search: PreparedChunkSearch,
    embedding_adapter: EmbeddingAdapter,
) -> tuple[QuestionRanking, ...]:
    """Run fixed queries within the verified scenario's exact candidate scope.

    The evaluation loaders have already applied production's
    executable-retrieval rule to the scenario's policies and this Question Set.

    Args:
        prepared: Verified document, chunking-operation, and policy scope.
        question_set: Versioned questions and their fixed searches.
        search: Repository that applies prepared scope and provenance filters.
        embedding_adapter: Provider that embeds semantic queries under the policy.

    Returns:
        Per-question method rankings and their reciprocal rank fusion. Keyword
        rankings are included only when the scenario's keyword policy is enabled.

    Raises:
        ValueError: If a citation escapes prepared scope, or search results
            violate a fixed query's limit or chunk uniqueness.
    """
    keyword_policy = prepared.scenario.keyword_policy

    def validate_scope(results: list[RetrievedChunk]) -> list[RetrievedChunk]:
        """Reject citations outside the exact prepared scope for either method.

        Args:
            results: Ranked citations returned by a prepared search.

        Returns:
            The unchanged list after every citation passes scope validation.

        Raises:
            ValueError: If a document, operation, or embedding identity is outside
                the prepared scenario.
        """
        for chunk in results:
            if (
                chunk.document_id not in prepared.document_ids
                or chunk.operation_id not in prepared.chunking_operation_ids
                or (
                    chunk.embedding_policy_id,
                    chunk.embedding_policy_version,
                    chunk.embedding_model,
                    chunk.embedding_model_revision,
                )
                != (
                    prepared.embedding_policy.policy_id,
                    prepared.embedding_policy.version,
                    prepared.embedding_policy.model,
                    prepared.embedding_policy.model_revision,
                )
            ):
                raise ValueError("Search returned a chunk outside prepared scope")
        return results

    async def search_prepared(
        vector: list[float], top_k: int, filters: RetrievalFilters
    ) -> list[RetrievedChunk]:
        """Search the prepared semantic scope and validate returned citations.

        Args:
            vector: Fixed-query vector produced by the pinned embedding policy.
            top_k: Fixed query's maximum number of results.
            filters: Fixed query's provenance filters.

        Returns:
            Ranked semantic citations that belong to the prepared scope.

        Raises:
            ValueError: If a returned citation escapes the prepared scope.
        """
        return validate_scope(
            await search.similarity_search_prepared(
                document_ids=prepared.document_ids,
                operation_ids=prepared.chunking_operation_ids,
                query_embedding=vector,
                embedding_policy=prepared.embedding_policy,
                top_k=top_k,
                filters=filters,
            )
        )

    async def search_keyword_prepared(
        query_text: str | tuple[str, ...], top_k: int, filters: RetrievalFilters
    ) -> list[RetrievedChunk]:
        """Search fixed-query keyword wording under the pinned keyword policy.

        Args:
            query_text: Plain wording or OR alternatives, without an embedding prefix.
            top_k: Fixed query's maximum number of results.
            filters: Fixed query's provenance filters.

        Returns:
            Ranked keyword citations within the prepared scope, or an empty list
            when the query has no matches.

        Raises:
            ValueError: If the keyword policy is missing or a returned citation
                escapes the prepared scope.
        """
        if keyword_policy is None:
            raise ValueError("Prepared scenario has no keyword policy")
        return validate_scope(
            await search.keyword_search_prepared(
                document_ids=prepared.document_ids,
                operation_ids=prepared.chunking_operation_ids,
                query_text=query_text,
                embedding_policy=prepared.embedding_policy,
                top_k=top_k,
                text_search_config=keyword_policy.text_search_config,
                filters=filters,
            )
        )

    return await retrieve_fixed_questions(
        question_set,
        embedding_policy=prepared.embedding_policy,
        embedding_adapter=embedding_adapter,
        search=search_prepared,
        rrf_k=prepared.scenario.retrieval_policy.rrf_k,
        keyword_search=(
            search_keyword_prepared
            if keyword_policy is not None and keyword_policy.enabled
            else None
        ),
    )
