"""One durable workflow for policy-selected SEC filing evidence."""

import logging
from dataclasses import dataclass
from collections.abc import Awaitable
from typing import Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.external_apis.adapters.object_storage import object_storage_from_settings
from app.domain.sec_filings import (
    DurableSecFilingDocument,
    FilingRecency,
    latest_first,
    submission_acceptance_time,
)
from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentUnavailableError,
    SECEdgarAcquisition,
    SelectedFilingDocument,
)
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
    filing_selection_policy,
)
from app.external_apis.adapters.sec_edgar.http_client import SecEdgarHttpClient
from app.services.documents.contracts import EmbeddingAdapter
from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingService
from app.services.documents.sec_edgar.ingestion import (
    SecFilingIngestionService,
    filing_document_identity,
)
from app.services.documents.sec_edgar.embeddings import (
    DatabaseEmbeddingClaimRenewer,
    SecFilingEmbeddingService,
    SentenceTransformersEmbeddingAdapter,
)
from app.services.documents.regulatory_filings.policies import (
    ChunkingPolicy,
    EmbeddingPolicy,
    validate_historical_policy_definitions,
)
from database.crud.documents.regulatory_filing_chunking_operations import (
    RegulatoryFilingChunkingOperationRepository,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.crud.research_jobs.submission_control import (
    ResearchSubmissionControlRepository,
)
from database.documents.models import (
    SecFilingProcessingJob,
    UnsearchableFilingCause,
)
from database.session import async_session_factory

SecFilingProcessingDispatcher = Callable[[UUID], Awaitable[object]]
_logger = logging.getLogger(__name__)

# The newest selected filing of each of these forms must be prepared; other
# selected filings that SEC keeps failing to serve are skipped.
_REQUIRED_LATEST_FORMS = ("10-K", "10-Q")
# After this many unavailable filings in a row, treat SEC as down and stop.
_MAX_CONSECUTIVE_UNAVAILABLE = 3


class SecUnavailableError(RuntimeError):
    """SEC failed to serve several filings in a row, so the job stops early."""


class SecFilingProcessingDispatchFailed(RuntimeError):
    """A submitted job could not be queued; it was saved as failed."""


class RequiredFilingUnavailableError(RuntimeError):
    """A filing the job cannot complete without was unavailable from SEC."""

    def __init__(self, selection: SelectedFilingDocument, reason: str) -> None:
        super().__init__(
            f"Required {selection.filing_metadata.form_type} "
            f"{selection.identity.accession_number} is unavailable from SEC: {reason}"
        )
        self.accession_number = selection.identity.accession_number


async def submit_sec_filing_processing_job(
    dispatch: SecFilingProcessingDispatcher,
    *,
    session: AsyncSession,
    ticker: str,
    owner_user_id: UUID,
    chunking_policy: ChunkingPolicy,
    embedding_policy: EmbeddingPolicy,
) -> SecFilingProcessingJob:
    """Commit a pending job for the owner, then queue it through `dispatch`.

    Raises:
        ResearchSubmissionsPaused: New work is paused; nothing was saved.
        SecFilingProcessingDispatchFailed: Queueing failed; the job is saved as failed.
    """
    # Held until the job commits, so a release pause waits for this admission.
    await ResearchSubmissionControlRepository(session).require_open()
    repository = SecFilingProcessingJobRepository(session)
    job = await repository.create_pending_job(
        ticker,
        filing_selection_policy=filing_selection_policy.model_dump(mode="json"),
        chunking_policy=chunking_policy,
        embedding_policy=embedding_policy,
        owner_user_id=owner_user_id,
    )
    await session.commit()
    try:
        await dispatch(job.id)
    except Exception as error:
        _logger.exception("SEC Filing Processing Job dispatch failed: %s", job.id)
        await repository.fail(job.id, f"Task dispatch failed: {type(error).__name__}")
        await session.commit()
        raise SecFilingProcessingDispatchFailed(
            f"SEC filing processing job {job.id} could not be queued"
        ) from error
    return job


async def read_sec_filing_processing_job(
    session: AsyncSession, job_id: UUID, owner_user_id: UUID
) -> tuple[SecFilingProcessingJob, list[str]] | None:
    """Read an owned job with its parse review findings, or None if not owned."""
    repository = SecFilingProcessingJobRepository(session)
    job = await repository.get_by_id_private(job_id, owner_user_id)
    if job is None:
        return None
    return job, await repository.get_parse_reviews(job)


async def run_sec_filing_processing_job(
    job_id: UUID, *, embedding_adapter: EmbeddingAdapter | None = None
) -> None:
    """Run saved policies with the supplied adapter or an invocation-local default."""

    async with async_session_factory() as session:
        repository = SecFilingProcessingJobRepository(session)
        job = await repository.claim_pending_job(job_id)
        await session.commit()
        if job is None:
            return
        try:
            selection_policy = FilingSelectionPolicy.model_validate(
                job.filing_selection_policy
            )
            chunking_policy = ChunkingPolicy.model_validate(job.chunking_policy)
            embedding_policy = EmbeddingPolicy.model_validate(job.embedding_policy)
            storage = object_storage_from_settings()
            async with SecEdgarHttpClient() as client:
                service = SecFilingProcessingService(
                    acquisition_factory=lambda ticker: SECEdgarAcquisition(
                        ticker, client, selection_policy
                    ),
                    ingestion_service=SecFilingIngestionService(
                        storage, SecFilingDocumentRepository(session), session=session
                    ),
                    chunking_service=RegulatoryFilingChunkingService(
                        storage,
                        RegulatoryFilingChunkingOperationRepository(
                            session, processing_job_id=job_id
                        ),
                        session=session,
                    ),
                    embedding_service=SecFilingEmbeddingService(
                        RegulatoryFilingChunkEmbeddingRepository(session),
                        embedding_policy,
                        embedding_adapter
                        if embedding_adapter is not None
                        else SentenceTransformersEmbeddingAdapter(),
                        session=session,
                        claim_renewer=DatabaseEmbeddingClaimRenewer(
                            async_session_factory
                        ),
                    ),
                    job_repository=repository,
                    session=session,
                    chunking_policy=chunking_policy,
                    embedding_policy=embedding_policy,
                )
                await service.process_claimed_job(job)
        except Exception as error:
            await repository.fail(job_id, f"{type(error).__name__}: {error}")
            await session.commit()


@dataclass
class _Progress:
    """What one processing job has done so far, read by its outcome record."""

    processed: int = 0
    chunks: int = 0
    embeddings: int = 0
    # The accession being chunked or embedded, or the required one SEC did not
    # serve; a failure while it is set marks that filing unsearchable.
    active_accession: str | None = None


class SecFilingProcessingService:
    """Select, acquire, reuse, chunk, and embed a complete Filing Set."""

    def __init__(
        self,
        *,
        acquisition_factory: Callable[[str], SECEdgarAcquisition],
        ingestion_service: SecFilingIngestionService,
        chunking_service: RegulatoryFilingChunkingService,
        embedding_service: SecFilingEmbeddingService,
        job_repository: SecFilingProcessingJobRepository,
        session: AsyncSession,
        chunking_policy: ChunkingPolicy,
        embedding_policy: EmbeddingPolicy,
    ) -> None:
        """Bind the processing steps and the session that `job_repository` stages in.

        Each job record commits on `session` as soon as it is written, so
        progress and the terminal outcome are durable while later steps run.
        """
        validate_historical_policy_definitions(chunking_policy, embedding_policy)
        self._acquisition_factory = acquisition_factory
        self._ingestion_service = ingestion_service
        self._chunking_service = chunking_service
        self._embedding_service = embedding_service
        self._job_repository = job_repository
        self._session = session
        self._chunking_policy = chunking_policy

    async def process_claimed_job(self, job: SecFilingProcessingJob) -> None:
        """Process a job already claimed by a worker and record its outcome."""

        progress = _Progress()
        try:
            documents = await self._select_and_resolve(job, progress)
            await self._process_documents(documents, progress)
            await self._job_repository.complete(
                job.id,
                selected_document_count=len(documents),
                processed_document_count=progress.processed,
                chunk_count=progress.chunks,
                embedding_count=progress.embeddings,
            )
            await self._session.commit()
        except Exception as error:
            await self._fail(job, error, progress)

    async def _select_and_resolve(
        self, job: SecFilingProcessingJob, progress: _Progress
    ) -> list[DurableSecFilingDocument]:
        """Record the selection and return its available Documents in selection order.

        Raises:
            RequiredFilingUnavailableError: SEC did not serve a required filing;
                its accession is left active for the failure record.
        """

        acquisition = self._acquisition_factory(job.ticker)
        selected = await acquisition.select()
        await self._job_repository.record_selected(job.id, selected)
        await self._session.commit()
        documents, unavailable = await self._resolve_documents(acquisition, selected)
        if unavailable:
            self._log_unavailable(job, unavailable)
            required = self._required_unavailable(selected, unavailable)
            if required is not None:
                progress.active_accession = required.accession_number
                raise required
            await self._job_repository.exclude_unavailable(job.id, unavailable)
            await self._session.commit()
        await self._job_repository.associate_documents(job.id, documents)
        await self._session.commit()
        return documents

    async def _process_documents(
        self, documents: list[DurableSecFilingDocument], progress: _Progress
    ) -> None:
        """Chunk and embed each Document, keeping its accession active meanwhile."""

        for document in documents:
            progress.active_accession = document.accession_number
            result = await self._chunking_service.ensure_chunked(
                document.id, chunking_policy=self._chunking_policy
            )
            embeddings_reused = await self._embedding_service.ensure_embeddings(result)
            if not (result.reused and embeddings_reused):
                progress.processed += 1
            progress.chunks += len(result.chunks)
            progress.embeddings += len(result.chunks)
            progress.active_accession = None

    async def _fail(
        self, job: SecFilingProcessingJob, error: Exception, progress: _Progress
    ) -> None:
        """Record the failure, marking the active accession unsearchable."""

        await self._job_repository.fail(
            job.id,
            f"{type(error).__name__}: {error}",
            unsearchable_accession=progress.active_accession,
            unsearchable_cause=UnsearchableFilingCause.SEC_UNAVAILABLE
            if isinstance(error, RequiredFilingUnavailableError)
            else None,
        )
        await self._session.commit()

    async def _resolve_documents(
        self, acquisition: SECEdgarAcquisition, selected: list[SelectedFilingDocument]
    ) -> tuple[
        list[DurableSecFilingDocument], list[tuple[SelectedFilingDocument, str]]
    ]:
        """Reuse globally held evidence and acquire only selected identities missing it.

        Returns:
            The available Documents in selection order, and each selection SEC
            kept failing to serve with the reason.
        """

        existing = await self._ingestion_service.find_existing(
            [selection.identity for selection in selected]
        )
        held = {filing_document_identity(document) for document in existing}
        missing = [
            selection for selection in selected if selection.identity not in held
        ]
        reused = await self._ingestion_service.reuse_existing(existing)
        created = []
        unavailable: list[tuple[SelectedFilingDocument, str]] = []
        required = {selection.identity for selection in _required_selections(selected)}
        consecutive_unavailable = 0
        for selection in missing:
            try:
                retrieved = await acquisition.retrieve_documents([selection])
            except FilingDocumentUnavailableError as error:
                unavailable.append((selection, error.reason))
                if selection.identity in required:
                    # The job fails on this filing, so the rest need not wait.
                    break
                consecutive_unavailable += 1
                if consecutive_unavailable >= _MAX_CONSECUTIVE_UNAVAILABLE:
                    raise SecUnavailableError(
                        f"SEC failed to serve {consecutive_unavailable} filings "
                        f"in a row; last {selection.identity.accession_number}: "
                        f"{error.reason}"
                    ) from error
                continue
            consecutive_unavailable = 0
            # Save each download at once so a later error or rerun keeps it.
            created.extend(await self._ingestion_service.ingest(retrieved))
        by_identity = {
            filing_document_identity(document): document
            for document in [*reused, *created]
        }
        documents = [
            by_identity[selection.identity]
            for selection in selected
            if selection.identity in by_identity
        ]
        return documents, unavailable

    @staticmethod
    def _required_unavailable(
        selected: list[SelectedFilingDocument],
        unavailable: list[tuple[SelectedFilingDocument, str]],
    ) -> RequiredFilingUnavailableError | None:
        """Return the error for a required filing SEC did not serve, if any.

        The newest selected 10-K and 10-Q are required, and so is at least one
        filing: a job whose every selected document is unavailable fails.
        """
        reasons = {selection.identity: reason for selection, reason in unavailable}
        for latest in _required_selections(selected):
            if latest.identity in reasons:
                return RequiredFilingUnavailableError(latest, reasons[latest.identity])
        if len(unavailable) == len(selected):
            selection, reason = unavailable[0]
            return RequiredFilingUnavailableError(selection, reason)
        return None

    @staticmethod
    def _log_unavailable(
        job: SecFilingProcessingJob,
        unavailable: list[tuple[SelectedFilingDocument, str]],
    ) -> None:
        for selection, reason in unavailable:
            _logger.warning(
                "SEC Filing Processing Job %s skipped unavailable filing "
                "(accession=%s, form=%s, reason=%s)",
                job.id,
                selection.identity.accession_number,
                selection.filing_metadata.form_type,
                reason,
            )


def _selection_recency(selection: SelectedFilingDocument) -> FilingRecency:
    return FilingRecency(
        accepted_at=submission_acceptance_time(
            selection.filing_metadata.submission_metadata
        ),
        cik=selection.identity.cik,
        accession_number=selection.identity.accession_number,
        document_name=selection.identity.document_name,
    )


def _required_selections(
    selected: list[SelectedFilingDocument],
) -> list[SelectedFilingDocument]:
    """Return the latest selected filing of each required form.

    Uses the shared filing order, so the required filing is the one the
    Pinned Retrieval Scope would choose first.
    """
    required = []
    for form in _REQUIRED_LATEST_FORMS:
        of_form = [
            selection
            for selection in selected
            if selection.filing_metadata.form_type == form
        ]
        if of_form:
            required.append(latest_first(of_form, _selection_recency)[0])
    return required
