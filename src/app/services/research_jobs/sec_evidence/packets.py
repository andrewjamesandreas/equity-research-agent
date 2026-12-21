"""Prepare a ResearchJob's SEC filings and publish its cited Evidence Packet.

Preparation links the job's one SEC Filing Processing Job and publishes its
Pinned Retrieval Scope; execution runs the pinned Question Set over that scope
into one complete packet.
"""

import asyncio
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents import contracts
from app.services.documents.sec_edgar import embeddings, processing
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
    filing_selection_policy,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    PublishedEvidencePacket,
    SecFilingRetrievalService,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    LatestFilingsPolicy,
)
from database.crud.documents import (
    regulatory_filing_chunk_embeddings,
    sec_evidence_packets,
    sec_filing_processing_jobs,
    sec_retrieval_configurations,
    sec_retrieval_scopes,
)
from database.crud.research_jobs import jobs
from database.documents import models as document_models
from database.research_jobs import models as job_models
from database.session import async_session_factory


ACQUIRED_FILINGS_PER_FORM = 2
"""Filings acquired per form for a scoped ResearchJob, one more than the default
scope so the next-latest filing is already prepared if a scope needs it."""


async def prepare_evidence_packet(
    research_job_id: UUID, user_id: UUID
) -> PublishedEvidencePacket:
    """Prepare the job's SEC filings, then return its complete Evidence Packet.

    One embedding adapter embeds the filings and the fixed queries, and is
    released when the packet is returned.

    Args:
        research_job_id: ResearchJob whose pinned SEC configuration is used.
        user_id: User authorized to access that ResearchJob.

    Returns:
        The reused or newly published SEC Evidence Packet.
    """
    adapter = embeddings.SentenceTransformersEmbeddingAdapter()
    await prepare_sec_evidence(research_job_id, embedding_adapter=adapter)
    return await execute_sec_question_set(
        research_job_id, user_id, embedding_adapter=adapter
    )


def selection_policy_for_scope(
    latest_filings: LatestFilingsPolicy | None,
) -> FilingSelectionPolicy:
    """Return the Filing Selection Policy that covers a Pinned Retrieval Scope.

    Each form is limited to the larger of `ACQUIRED_FILINGS_PER_FORM` and the
    scope's own count, so the selection always contains every filing the scope
    can choose. Historical configurations without a scope search their full
    selection, so they keep the unlimited policy.

    Args:
        latest_filings: The pinned configuration's per-form retrieval counts.

    Returns:
        The policy to save on the ResearchJob's SEC Filing Processing Job.
    """
    if latest_filings is None:
        return filing_selection_policy
    return filing_selection_policy.model_copy(
        update={
            "latest_per_form": {
                form: max(
                    ACQUIRED_FILINGS_PER_FORM, latest_filings.per_form.get(form, 0)
                )
                for form in sorted(filing_selection_policy.forms)
            }
        }
    )


async def prepare_sec_evidence(
    research_job_id: UUID,
    *,
    embedding_adapter: contracts.EmbeddingAdapter | None = None,
) -> None:
    """Prepare all selected representations and publish the configured retrieval pin.

    Args:
        research_job_id: ResearchJob whose permanent SEC configuration is prepared.
        embedding_adapter: Optional invocation-owned document/query adapter.

    Raises:
        ValueError: Configuration or scope metadata is missing or inconsistent.
        RuntimeError: Processing fails or the Selected Filing Set is empty.
    """
    async with async_session_factory() as session:
        research_job, processing_job = await _link_processing_job(
            session, research_job_id
        )
        # Commit a new link, or release the ResearchJob lock on reuse.
        await session.commit()

    if processing_job.status is document_models.SecFilingProcessingJobStatus.PENDING:
        # The durable pending->running transition in the worker excludes a
        # second processor if two deliveries observe pending concurrently.
        await processing.run_sec_filing_processing_job(
            processing_job.id, embedding_adapter=embedding_adapter
        )

    await _wait_for_processing_job(research_job_id, processing_job.id)
    async with async_session_factory() as session:
        await sec_retrieval_scopes.SecRetrievalScopeRepository(
            session
        ).ensure_for_research_job(research_job_id, research_job.user_id)
        await session.commit()


async def _link_processing_job(
    session: AsyncSession, research_job_id: UUID
) -> tuple[job_models.ResearchJob, document_models.SecFilingProcessingJob]:
    """Stage the job's one SEC Filing Processing Job under its pinned settings.

    Raises:
        ValueError: The job, or its pinned configuration, is missing.
    """
    research_job = await jobs.ResearchJobRepository(session).get_by_id_internal(
        research_job_id
    )
    if research_job is None:
        raise ValueError(f"ResearchJob {research_job_id} does not exist")
    if research_job.sec_retrieval_configuration_id is None:
        raise ValueError("ResearchJob has no pinned SEC retrieval configuration")
    registered = await sec_retrieval_configurations.SecRetrievalConfigurationRepository(
        session
    ).get_for_research_job(
        research_job.sec_retrieval_configuration_id,
        research_job_id,
        research_job.user_id,
    )
    if registered is None:
        raise ValueError(
            "Pinned SEC retrieval configuration is missing or inaccessible"
        )
    settings = registered.configuration.execution_settings
    (
        processing_job,
        _created,
    ) = await sec_filing_processing_jobs.SecFilingProcessingJobRepository(
        session
    ).ensure_for_research_job(
        research_job_id,
        filing_selection_policy=selection_policy_for_scope(
            settings.latest_filings
        ).model_dump(mode="json"),
        chunking_policy=settings.chunking_policy.model_dump(mode="json"),
        embedding_policy=settings.embedding_policy.model_dump(mode="json"),
    )
    return research_job, processing_job


async def _wait_for_processing_job(
    research_job_id: UUID, sec_processing_job_id: UUID
) -> None:
    """Poll the linked SEC Filing Processing Job until it completes.

    Raises:
        RuntimeError: The job is missing, failed, or selected no filings.
    """
    while True:
        async with async_session_factory() as session:
            job = await sec_filing_processing_jobs.SecFilingProcessingJobRepository(
                session
            ).get(sec_processing_job_id)
            if job is None or job.research_job_id != research_job_id:
                raise RuntimeError("Linked SEC Filing Processing Job is missing")
            if job.status is document_models.SecFilingProcessingJobStatus.FAILED:
                raise RuntimeError(
                    f"SEC Filing Processing Job failed: {job.failure_detail or 'unknown failure'}"
                )
            if job.status is document_models.SecFilingProcessingJobStatus.COMPLETED:
                if job.selected_document_count == 0:
                    raise RuntimeError(
                        "Insufficient filing coverage: Selected Filing Set is empty"
                    )
                return
        await asyncio.sleep(0.25)


class SecQuestionSetExecutor:
    """Run fixed searches only within a ResearchJob's completed Selected Filing Set."""

    def __init__(
        self,
        packet_store: sec_evidence_packets.SecEvidencePacketRepository,
        retrieval: SecFilingRetrievalService,
        *,
        session: AsyncSession,
    ) -> None:
        """Bind packet persistence and ResearchJob-authorized retrieval.

        Args:
            packet_store: Repository for owned scope checks and atomic packets.
            retrieval: Search service for the linked Selected Filing Set.
            session: The session `packet_store` stages in; it commits the
                unsearchable-filing record before the error is raised.
        """
        self._packet_store = packet_store
        self._retrieval = retrieval
        self._session = session

    async def execute(
        self, research_job_id: UUID, user_id: UUID
    ) -> PublishedEvidencePacket:
        """Return a complete packet for the job's pinned fixed queries.

        Args:
            research_job_id: ResearchJob whose Selected Filing Set is searched.
            user_id: User authorized to access that ResearchJob.

        Returns:
            A reused or newly published packet with every query outcome.

        Raises:
            PermissionError: The user does not own the ResearchJob.
            ValueError: The job has no pinned configuration or its SEC scope
                is unready.
        """
        configuration = await self._packet_store.get_pinned_configuration(
            research_job_id, user_id
        )
        if configuration is None:
            raise ValueError("ResearchJob has no pinned SEC retrieval configuration")
        execution_settings = configuration.configuration.execution_settings
        processing_job_id = await self._packet_store.require_ready_scope(
            research_job_id, user_id
        )
        existing = await self._packet_store.get(
            research_job_id, user_id, configuration=configuration
        )
        if existing is not None:
            if existing.processing_job_id != processing_job_id:
                raise ValueError(
                    "Packet processing job does not match ResearchJob scope"
                )
            return existing

        unsearchable = await self._packet_store.first_unsearchable_filing(
            research_job_id, user_id, processing_job_id, execution_settings
        )
        if unsearchable is not None:
            # Commit the record before raising so the failure can name the filing.
            await self._packet_store.record_unsearchable_filing(
                processing_job_id, unsearchable
            )
            await self._session.commit()
            policy = execution_settings.chunking_policy
            raise ValueError(
                f"SEC filing {unsearchable} has no complete searchable chunks "
                f"under {policy.policy_id}/{policy.version}"
            )
        rankings = await self._retrieval.retrieve_question_set_for_research_job(
            research_job_id,
            user_id,
            execution_settings,
            expected_processing_job_id=processing_job_id,
        )
        return await self._packet_store.publish(
            research_job_id,
            user_id,
            tuple(query for ranking in rankings for query in ranking.queries),
            configuration=configuration,
            expected_processing_job_id=processing_job_id,
        )


async def execute_sec_question_set(
    research_job_id: UUID,
    user_id: UUID,
    *,
    embedding_adapter: contracts.EmbeddingAdapter | None = None,
) -> PublishedEvidencePacket:
    """Execute the pinned Question Set with production persistence and embeddings.

    Args:
        research_job_id: ResearchJob whose SEC evidence is searched.
        user_id: User authorized to access that ResearchJob.
        embedding_adapter: Optional invocation-owned adapter; defaults to a local one.

    Returns:
        The complete cited SEC Evidence Packet.
    """

    async with async_session_factory() as session:
        retrieval = SecFilingRetrievalService(
            sec_filing_processing_jobs.SecFilingProcessingJobRepository(session),
            regulatory_filing_chunk_embeddings.RegulatoryFilingChunkEmbeddingRepository(
                session
            ),
            embedding_adapter
            if embedding_adapter is not None
            else embeddings.SentenceTransformersEmbeddingAdapter(),
        )
        return await SecQuestionSetExecutor(
            sec_evidence_packets.SecEvidencePacketRepository(
                session, async_session_factory
            ),
            retrieval,
            session=session,
        ).execute(research_job_id, user_id)
