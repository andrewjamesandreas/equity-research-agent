"""Prepare complete, policy-specific retrieval scope from pinned SEC documents."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.contracts import EmbeddingAdapter, EmbeddingClaimRenewer
from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingResult
from app.services.documents.sec_edgar.embeddings import SecFilingEmbeddingService
from evaluation.sec_retrieval.contracts import (
    RetrievalScenario,
)
from evaluation.sec_retrieval.resolver import (
    ResolvedPinnedDocument,
)
from app.services.documents.regulatory_filings import policies
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)


class ScenarioPreparationError(RuntimeError):
    """Required retrieval representations could not be prepared completely."""


class ChunkingService(Protocol):
    """Complete or reuse a whole-document chunking operation."""

    async def ensure_chunked(
        self, document_id: int, *, chunking_policy: policies.ChunkingPolicy
    ) -> RegulatoryFilingChunkingResult:
        """Return a complete chunk set for the document and resolved policy.

        Args:
            document_id: Stored SEC document to prepare.
            chunking_policy: Exact policy for the required chunk set.

        Returns:
            The completed operation and all its chunks.
        """
        ...


@dataclass(frozen=True, slots=True)
class PreparedRetrievalScenario:
    """Exact candidate scope and policies for one prepared evaluation scenario.

    Document and operation IDs correspond positionally in manifest order. The
    scenario retains the chunking, query and retrieval policy identities.
    """

    scenario: RetrievalScenario
    document_ids: tuple[int, ...]
    chunking_operation_ids: tuple[UUID, ...]
    embedding_policy: policies.EmbeddingPolicy


async def prepare_retrieval_scenario(
    scenario: RetrievalScenario,
    documents: tuple[ResolvedPinnedDocument, ...],
    *,
    chunking_service: ChunkingService,
    embedding_repository: RegulatoryFilingChunkEmbeddingRepository,
    embedding_adapter: EmbeddingAdapter,
    claim_renewer: EmbeddingClaimRenewer,
    session: AsyncSession,
) -> PreparedRetrievalScenario:
    """Materialize exact-policy chunks and embeddings for pinned documents.

    Reuse compatible completed work and retry incomplete representations. The
    returned scope follows the order of ``documents`` and is available only
    after every required chunk set and embedding is complete.

    Args:
        scenario: Versioned policy choices for the evaluation.
        documents: Previously resolved, verified SEC documents.
        chunking_service: Completes or reuses whole-document chunk sets.
        embedding_repository: Stores policy-specific embedding lifecycles.
        embedding_adapter: Produces vectors for missing embeddings.
        claim_renewer: Renews embedding ownership through independent sessions.
        session: The session `embedding_repository` stages in; embedding
            claims and outcomes commit on it.

    Returns:
        The exact document, operation, and policy scope for retrieval.

    Raises:
        ValueError: If document IDs repeat or a policy is unsupported or
            inconsistent with the scenario.
        ScenarioPreparationError: If required chunks or embeddings remain
            incomplete or incompatible.
    """
    if not documents or len({document.document_id for document in documents}) != len(
        documents
    ):
        raise ValueError("Resolved document set must contain unique document IDs")
    chunking_policy = scenario.chunking_policy
    embedding_policy = scenario.embedding_policy

    embedding_service = SecFilingEmbeddingService(
        embedding_repository,
        embedding_policy,
        embedding_adapter,
        session=session,
        claim_renewer=claim_renewer,
    )
    operation_ids: list[UUID] = []
    for document in documents:
        result = await chunking_service.ensure_chunked(
            document.document_id, chunking_policy=chunking_policy
        )
        if (
            result.document_id != document.document_id
            or result.document_sha256 != document.document_sha256
            or result.chunking_policy_id != chunking_policy.policy_id
            or result.chunking_policy_version != chunking_policy.version
            or not result.chunks
        ):
            raise ScenarioPreparationError(
                f"Incomplete or incompatible chunking result for document {document.document_id}"
            )
        try:
            await embedding_service.ensure_embeddings(result)
        except RuntimeError as error:
            raise ScenarioPreparationError(
                f"Embeddings incomplete for document {document.document_id}"
            ) from error
        operation_ids.append(result.operation_id)

    return PreparedRetrievalScenario(
        scenario=scenario,
        document_ids=tuple(document.document_id for document in documents),
        chunking_operation_ids=tuple(operation_ids),
        embedding_policy=embedding_policy,
    )
