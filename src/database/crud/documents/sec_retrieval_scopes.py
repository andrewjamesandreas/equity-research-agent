"""Atomically pin and recover owned ResearchJob latest-filings retrieval scopes."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.sec_filings import (
    as_utc,
    is_supported_sec_form,
    submission_acceptance_time,
)
from app.services.research_jobs.sec_evidence.retrieval_scope import (
    RetrievalScopeDocument,
    RetrievalScopeSnapshot,
    select_latest_filings,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    LatestFilingsPolicy,
    RetrievalExecutionSettings,
)
from database.research_jobs.models import ResearchJob
from database.crud.documents.sec_retrieval_configurations import (
    RegisteredSecRetrievalConfiguration,
    SecRetrievalConfigurationRepository,
)
from database.documents.models import (
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
    SecRetrievalScope,
)


@dataclass(frozen=True)
class PinnedSecRetrievalScope:
    """Durable scope identity and its complete immutable selection."""

    id: UUID
    research_job_id: UUID
    processing_job_id: UUID
    configuration_record_id: UUID
    configuration_execution_digest: str
    snapshot: RetrievalScopeSnapshot


class SecRetrievalScopeRepository:
    """The caller owns the transaction; pinning locks its ResearchJob until commit."""

    def __init__(self, session: AsyncSession) -> None:
        """Bind the caller's transaction for owned reads and atomic pinning.

        Args:
            session: Session whose caller commits or rolls back scope publication.
        """
        self.session = session

    async def get_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> PinnedSecRetrievalScope | None:
        """Validate the persisted pin; legacy settings have no retrieval subset.

        Args:
            research_job_id: ResearchJob whose saved scope is requested.
            user_id: User who must own that ResearchJob.

        Returns:
            The validated saved scope, or None for historical full-set retrieval.

        Raises:
            PermissionError: The ResearchJob is not owned by this user.
            ValueError: A required scope is missing or inconsistent with its job.
        """
        job = await self._owned_job(research_job_id, user_id)
        configuration = await self._configuration(job)
        return await self._get_for_job(job, configuration)

    async def _get_for_job(
        self,
        job: ResearchJob,
        configuration: RegisteredSecRetrievalConfiguration | None,
        *,
        prepared: SecFilingProcessingJob | None = None,
    ) -> PinnedSecRetrievalScope | None:
        """Share fresh owned records inside packet/input reconstruction only."""
        _require_configuration_pin(job, configuration)
        row = await self._saved_scope_row(job.id)
        if configuration is None or _latest_filings_policy(configuration) is None:
            if row is not None:
                raise ValueError(
                    "Legacy ResearchJob unexpectedly has a retrieval scope"
                )
            return None
        if row is None:
            raise ValueError(
                "ResearchJob pinned retrieval scope is missing; prepare SEC evidence first"
            )
        _require_row_matches_pins(row, job, configuration)
        settings = configuration.configuration.execution_settings
        if prepared is None:
            await self._require_prepared_job(job, settings)
        else:
            self._validate_prepared_job(job, settings, prepared)
        snapshot = _verified_snapshot(row)
        await self._require_selected_identities(row, snapshot)
        return PinnedSecRetrievalScope(
            row.id,
            row.research_job_id,
            row.processing_job_id,
            row.configuration_record_id,
            row.configuration_execution_digest,
            snapshot,
        )

    async def ensure_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> PinnedSecRetrievalScope | None:
        """Publish a complete pin once, serializing repeated/concurrent preparation.

        Candidates come exclusively from the authoritative completed Selected
        Filing Set. Existing pins are recovered without running selection again.

        Args:
            research_job_id: Prepared ResearchJob whose scope is published.
            user_id: User who must own that ResearchJob.

        Returns:
            The existing or newly published scope, or None for historical settings.

        Raises:
            PermissionError: The ResearchJob is not owned by this user.
            ValueError: Preparation, acceptance metadata, or pins are invalid,
                or the configured retrieval scope is empty.
        """
        job = await self._owned_job(research_job_id, user_id, lock=True)
        configuration = await self._configuration(job)
        policy = _latest_filings_policy(configuration)
        if configuration is None or policy is None or await self._has_scope(job.id):
            return await self.get_for_research_job(research_job_id, user_id)
        processing = await self._require_prepared_job(
            job, configuration.configuration.execution_settings
        )
        documents = await self._require_selected_filing_documents(processing)
        snapshot = select_latest_filings(
            _scope_candidates(documents), policy=policy, cutoff=job.created_at
        )
        self.session.add(_scope_row(job, processing, configuration, snapshot))
        # Flush only: the caller's commit publishes the pin and releases the lock.
        await self.session.flush()
        return await self.get_for_research_job(research_job_id, user_id)

    async def _has_scope(self, research_job_id: UUID) -> bool:
        """Report whether this ResearchJob already has a published scope."""
        existing_id = await self.session.scalar(
            select(SecRetrievalScope.id).where(
                SecRetrievalScope.research_job_id == research_job_id
            )
        )
        return existing_id is not None

    async def _saved_scope_row(self, research_job_id: UUID) -> SecRetrievalScope | None:
        """Read the ResearchJob's saved scope row fresh from the database."""
        return await self.session.scalar(
            select(SecRetrievalScope)
            .where(SecRetrievalScope.research_job_id == research_job_id)
            .execution_options(populate_existing=True)
        )

    async def _require_selected_filing_documents(
        self, processing: SecFilingProcessingJob
    ) -> Sequence[SecFilingDocument]:
        """Load every Selected Filing Set document, or raise if any is absent."""
        selections = (
            await self.session.scalars(
                select(SecFilingProcessingJobDocument).where(
                    SecFilingProcessingJobDocument.processing_job_id == processing.id
                )
            )
        ).all()
        if not selections or any(
            item.filing_document_id is None for item in selections
        ):
            raise ValueError("Selected Filing Set is empty or incompletely prepared")
        documents = (
            await self.session.scalars(
                select(SecFilingDocument).where(
                    SecFilingDocument.id.in_(
                        [item.filing_document_id for item in selections]
                    )
                )
            )
        ).all()
        if len(documents) != len(selections):
            raise ValueError("Selected Filing Set has missing documents")
        return documents

    async def _require_selected_identities(
        self, row: SecRetrievalScope, snapshot: RetrievalScopeSnapshot
    ) -> None:
        """Require the snapshot's documents to match the Selected Filing Set rows."""
        identities = (
            await self.session.execute(
                select(
                    SecFilingDocument.id,
                    SecFilingDocument.cik,
                    SecFilingDocument.accession_number,
                    SecFilingDocument.document_name,
                )
                .join(
                    SecFilingProcessingJobDocument,
                    SecFilingProcessingJobDocument.filing_document_id
                    == SecFilingDocument.id,
                )
                .where(
                    SecFilingProcessingJobDocument.processing_job_id
                    == row.processing_job_id,
                    SecFilingDocument.id.in_(snapshot.document_ids),
                )
            )
        ).all()
        if set(identities) != {
            (
                document.document_id,
                document.cik,
                document.accession_number,
                document.document_name,
            )
            for document in snapshot.documents
        }:
            raise ValueError(
                "Retrieval scope identities differ from Selected Filing Set"
            )

    async def _require_prepared_job(
        self, job: ResearchJob, settings: RetrievalExecutionSettings
    ) -> SecFilingProcessingJob:
        """Require the same completed representations for publication and recovery."""
        if job.sec_filing_processing_job_id is None:
            raise ValueError("ResearchJob has no authoritative SEC job")
        processing = await self.session.get(
            SecFilingProcessingJob,
            job.sec_filing_processing_job_id,
            populate_existing=True,
        )
        self._validate_prepared_job(job, settings, processing)
        if processing is None:
            raise ValueError("Authoritative SEC job is unavailable")
        return processing

    @staticmethod
    def _validate_prepared_job(
        job: ResearchJob,
        settings: RetrievalExecutionSettings,
        processing: SecFilingProcessingJob | None,
    ) -> None:
        """Check fresh prepared state without issuing another read in the operation."""
        if (
            processing is None
            or processing.id != job.sec_filing_processing_job_id
            or processing.research_job_id != job.id
            or processing.ticker != job.ticker
            or processing.status is not SecFilingProcessingJobStatus.COMPLETED
        ):
            raise ValueError(
                "Authoritative SEC job must be completed before retrieval pinning"
            )
        if processing.chunking_policy != settings.chunking_policy.model_dump(
            mode="json"
        ) or processing.embedding_policy != settings.embedding_policy.model_dump(
            mode="json"
        ):
            raise ValueError("Prepared policies differ from pinned configuration")

    async def _owned_job(
        self, job_id: UUID, user_id: UUID, *, lock: bool = False
    ) -> ResearchJob:
        """Read fresh owned state, optionally locking it until transaction end."""
        statement = select(ResearchJob).where(
            ResearchJob.id == job_id, ResearchJob.user_id == user_id
        )
        if lock:
            statement = statement.with_for_update()
        job = await self.session.scalar(
            statement.execution_options(populate_existing=True)
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        return job

    async def _configuration(
        self, job: ResearchJob
    ) -> RegisteredSecRetrievalConfiguration | None:
        """Recover the permanent configuration without consulting source YAML."""
        if job.sec_retrieval_configuration_id is None:
            return None
        configuration = await SecRetrievalConfigurationRepository(
            self.session
        ).get_for_research_job(job.sec_retrieval_configuration_id, job.id, job.user_id)
        if configuration is None:
            raise ValueError("ResearchJob pinned configuration is unavailable")
        return configuration


def _latest_filings_policy(
    configuration: RegisteredSecRetrievalConfiguration | None,
) -> LatestFilingsPolicy | None:
    """Return the pinned latest-filings policy; None means legacy full-set retrieval."""
    if configuration is None:
        return None
    return configuration.configuration.execution_settings.latest_filings


def _require_configuration_pin(
    job: ResearchJob, configuration: RegisteredSecRetrievalConfiguration | None
) -> None:
    """Require a recovered configuration to be the one the ResearchJob pins."""
    if (
        configuration is not None
        and configuration.id != job.sec_retrieval_configuration_id
    ):
        raise ValueError("Retrieval configuration differs from the ResearchJob pin")


def _require_row_matches_pins(
    row: SecRetrievalScope,
    job: ResearchJob,
    configuration: RegisteredSecRetrievalConfiguration,
) -> None:
    """Require the saved scope to carry the ResearchJob's job, configuration and cutoff."""
    if (
        row.processing_job_id != job.sec_filing_processing_job_id
        or row.configuration_record_id != configuration.id
        or row.configuration_execution_digest
        != configuration.configuration.execution_digest
        or as_utc(row.cutoff) != as_utc(job.created_at)
    ):
        raise ValueError("Retrieval scope differs from ResearchJob pins")


def _verified_snapshot(row: SecRetrievalScope) -> RetrievalScopeSnapshot:
    """Parse the stored snapshot, or raise if it disagrees with its row."""
    snapshot = RetrievalScopeSnapshot.model_validate(row.snapshot)
    if snapshot.content_digest != row.content_digest or snapshot.cutoff != as_utc(
        row.cutoff
    ):
        raise ValueError("Stored retrieval scope differs from its snapshot")
    return snapshot


def _scope_candidates(
    documents: Sequence[SecFilingDocument],
) -> list[RetrievalScopeDocument]:
    """Turn supported-form documents into candidates; other forms are skipped."""
    candidates = []
    for document in documents:
        if not is_supported_sec_form(document.form_type):
            continue
        candidates.append(
            RetrievalScopeDocument(
                document_id=document.id,
                cik=document.cik,
                accession_number=document.accession_number,
                document_name=document.document_name,
                form_type=document.form_type,
                accepted_at=_require_acceptance_time(document),
            )
        )
    return candidates


def _require_acceptance_time(document: SecFilingDocument) -> datetime:
    """Read the SEC acceptance time, or raise naming the unreadable document."""
    metadata = document.submission_metadata
    if not isinstance(metadata, dict):
        raise ValueError(f"Invalid SEC acceptance metadata for document {document.id}")
    try:
        return submission_acceptance_time(metadata)
    except ValueError as exc:
        label = f"{document.cik}/{document.accession_number}/{document.document_name}"
        raise ValueError(
            f"Invalid or missing SEC acceptance timestamp for {label}"
        ) from exc


def _scope_row(
    job: ResearchJob,
    processing: SecFilingProcessingJob,
    configuration: RegisteredSecRetrievalConfiguration,
    snapshot: RetrievalScopeSnapshot,
) -> SecRetrievalScope:
    """Build the immutable scope row that pins this selection to its ResearchJob."""
    return SecRetrievalScope(
        research_job_id=job.id,
        processing_job_id=processing.id,
        configuration_record_id=configuration.id,
        configuration_execution_digest=configuration.configuration.execution_digest,
        cutoff=snapshot.cutoff,
        content_digest=snapshot.content_digest,
        snapshot=snapshot.model_dump(mode="json"),
    )
