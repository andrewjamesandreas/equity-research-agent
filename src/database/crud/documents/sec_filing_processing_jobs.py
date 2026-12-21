"""Persistence for durable SEC Filing Processing Jobs and selected sets."""

from datetime import datetime, timezone
from re import fullmatch
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.external_apis.adapters.sec_edgar.acquisition import SelectedFilingDocument
from app.services.documents.regulatory_filings.policies import (
    RetiredSecParserError,
    expected_filing_parser_version,
    worker_parser_version,
)
from database.crud.base import SqlAlchemyBaseRepository
from database.crud.documents.regulatory_filing_chunking_operations import (
    selected_chunk_operation,
)
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
    UnsearchableFilingCause,
)
from database.research_jobs.models import ResearchJob, UnsearchableFiling
from database.crud.documents.sec_retrieval_scopes import SecRetrievalScopeRepository
from database.failure_details import failure_detail_for_storage

_ACCESSION = r"[0-9]{10}-[0-9]{2}-[0-9]{6}"
_POLICY_NAME = r"[A-Za-z0-9_.-]{1,80}/[A-Za-z0-9_.-]{1,80}"


class SecFilingProcessingJobRepository(
    SqlAlchemyBaseRepository[SecFilingProcessingJob]
):
    """Record each invocation and its complete, immutable Selected Filing Set.

    Methods stage and flush their changes; the caller commits.
    """

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(model=SecFilingProcessingJob, session=session)

    async def ensure_for_research_job(
        self,
        research_job_id: UUID,
        *,
        filing_selection_policy: dict[str, Any],
        chunking_policy: dict[str, Any],
        embedding_policy: dict[str, Any],
    ) -> tuple[SecFilingProcessingJob, bool]:
        """Create or reuse the sole SEC job with matching representation snapshots."""
        research_job = await self.session.scalar(
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if research_job is None:
            raise ValueError(f"ResearchJob {research_job_id} does not exist")
        if research_job.required_parser_version is not None and (
            expected_filing_parser_version(
                chunking_policy["policy_id"], chunking_policy["version"]
            )
            != research_job.required_parser_version
        ):
            raise ValueError("SEC job parser does not match the ResearchJob submission")
        if research_job.sec_filing_processing_job_id is not None:
            job = await self._job_or_raise(research_job.sec_filing_processing_job_id)
            if job.research_job_id != research_job_id:
                raise ValueError("SEC job belongs to another ResearchJob")
            if (
                job.chunking_policy != chunking_policy
                or job.embedding_policy != embedding_policy
            ):
                raise ValueError(
                    "SEC job policy snapshots do not match the pinned configuration"
                )
            return job, False

        job = await self._create_job(
            research_job.ticker,
            filing_selection_policy={
                **filing_selection_policy,
                "as_of": research_job.created_at.isoformat(),
            },
            chunking_policy=chunking_policy,
            embedding_policy=embedding_policy,
            owner_user_id=research_job.user_id,
            research_job_id=research_job.id,
        )
        research_job.sec_filing_processing_job_id = job.id
        await self.session.flush()
        return job, True

    async def create_pending_job(
        self,
        ticker: str,
        *,
        filing_selection_policy: dict[str, Any],
        chunking_policy: Any,
        embedding_policy: Any,
        owner_user_id: UUID,
    ) -> SecFilingProcessingJob:
        """Persist an API-owned job before its transport delivery is attempted."""

        job = await self._create_job(
            ticker,
            filing_selection_policy=filing_selection_policy,
            chunking_policy=chunking_policy.model_dump(mode="json"),
            embedding_policy=embedding_policy.model_dump(mode="json"),
            owner_user_id=owner_user_id,
            research_job_id=None,
        )
        await self.session.flush()
        return job

    async def _create_job(
        self,
        ticker: str,
        *,
        filing_selection_policy: dict[str, Any],
        chunking_policy: dict[str, Any],
        embedding_policy: dict[str, Any],
        owner_user_id: UUID | None,
        research_job_id: UUID | None,
    ) -> SecFilingProcessingJob:
        """Create one pending job that a worker claims later."""

        job = self.model(
            ticker=ticker,
            required_parser_version=expected_filing_parser_version(
                chunking_policy["policy_id"], chunking_policy["version"]
            ),
            filing_selection_policy=filing_selection_policy,
            chunking_policy=chunking_policy,
            embedding_policy=embedding_policy,
            user_id=owner_user_id,
            research_job_id=research_job_id,
            status=SecFilingProcessingJobStatus.PENDING,
        )
        self.session.add(job)
        await self.session.flush()
        return job

    async def claim_pending_job(self, job_id: UUID) -> SecFilingProcessingJob | None:
        """Claim a pending job once; duplicate Taskiq deliveries become no-ops.

        A job that requires a retired parser release is staged as failed and
        not claimed.
        """

        job = await self.session.scalar(
            select(self.model).where(self.model.id == job_id).with_for_update()
        )
        if job is None or job.status is not SecFilingProcessingJobStatus.PENDING:
            return None
        if job.required_parser_version is not None:
            try:
                job.worker_parser_version = worker_parser_version(
                    job.required_parser_version
                )
            except RetiredSecParserError as error:
                self.stage_failure(job, str(error))
                await self.session.flush()
                return None
        job.status = SecFilingProcessingJobStatus.RUNNING
        job.started_at = datetime.now(timezone.utc)
        await self.session.flush()
        return job

    async def get_by_id_private(
        self, job_id: UUID, user_id: UUID
    ) -> SecFilingProcessingJob | None:
        """Return an independently submitted job only to its requesting user."""

        return await self.session.scalar(
            select(self.model).where(
                self.model.id == job_id,
                self.model.user_id == user_id,
            )
        )

    async def get_parse_reviews(self, job: SecFilingProcessingJob) -> list[str]:
        """Read review findings for the selected documents and exact job policy."""
        operation = RegulatoryFilingChunkingOperation
        selection = SecFilingProcessingJobDocument
        policy = job.chunking_policy
        reviews = await self.session.scalars(
            select(operation.review_detail)
            .join(
                selection, selection.filing_document_id == operation.filing_document_id
            )
            .where(
                selection.processing_job_id == job.id,
                operation.review_detail.is_not(None),
                selected_chunk_operation(),
                operation.chunker_policy_id == policy.get("policy_id"),
                operation.chunker_policy_version == policy.get("version"),
                operation.chunker_strategy == policy.get("strategy"),
                operation.chunker_tokenizer == policy.get("tokenizer"),
                operation.chunker_max_tokens == policy.get("max_tokens"),
                operation.chunker_overlap_tokens == policy.get("overlap_tokens"),
            )
            .order_by(selection.accession_number, selection.document_name)
        )
        return [review for review in reviews if review is not None]

    async def get_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> SecFilingProcessingJob | None:
        """Resolve the SEC job linked to an owned ResearchJob.

        Args:
            research_job_id: ResearchJob whose authoritative SEC job is needed.
            user_id: User who must own that ResearchJob.

        Returns:
            The linked SEC job, or ``None`` when ownership or scope fails.
        """
        return await self.session.scalar(
            select(self.model)
            .join(
                ResearchJob,
                ResearchJob.sec_filing_processing_job_id == self.model.id,
            )
            .where(
                self.model.research_job_id == research_job_id,
                ResearchJob.id == research_job_id,
                ResearchJob.user_id == user_id,
                ResearchJob.ticker == self.model.ticker,
            )
        )

    async def retrieval_document_ids_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> tuple[int, ...] | None:
        """Resolve a required latest-filings pin, or the legacy whole-set scope.

        Args:
            research_job_id: ResearchJob whose saved retrieval selection is needed.
            user_id: User who must own that ResearchJob.

        Returns:
            Saved document IDs, or None for historical full-set retrieval.

        Raises:
            PermissionError: The ResearchJob is not owned by this user.
            ValueError: A required scope is missing or inconsistent with its pins.
        """
        scope = await SecRetrievalScopeRepository(self.session).get_for_research_job(
            research_job_id, user_id
        )
        return scope.snapshot.document_ids if scope else None

    async def record_selected(
        self, job_id: UUID, selections: Sequence[SelectedFilingDocument]
    ) -> None:
        """Persist every policy-selected identity before any missing download."""

        job = await self._job_or_raise(job_id)
        self._require_running(job)
        for selection in selections:
            identity = selection.identity
            existing = await self.session.scalar(
                select(SecFilingProcessingJobDocument).where(
                    SecFilingProcessingJobDocument.processing_job_id == job_id,
                    SecFilingProcessingJobDocument.cik == identity.cik,
                    SecFilingProcessingJobDocument.accession_number
                    == identity.accession_number,
                    SecFilingProcessingJobDocument.document_name
                    == identity.document_name,
                )
            )
            if existing is None:
                self.session.add(
                    SecFilingProcessingJobDocument(
                        processing_job_id=job_id,
                        cik=identity.cik,
                        accession_number=identity.accession_number,
                        document_name=identity.document_name,
                    )
                )
        job.selected_document_count = len(selections)
        await self.session.flush()

    async def exclude_unavailable(
        self, job_id: UUID, unavailable: Sequence[tuple[SelectedFilingDocument, str]]
    ) -> None:
        """Remove documents SEC did not serve from the Selected Filing Set.

        The job keeps each removed identity and its failure reason in
        `unavailable_filings`, so the set stays complete for what remains.

        Args:
            job_id: Running SEC Filing Processing Job.
            unavailable: Selected documents and the reason each was unavailable.
        """
        job = await self._job_or_raise(job_id)
        self._require_running(job)
        for selection, _reason in unavailable:
            identity = selection.identity
            await self.session.execute(
                delete(SecFilingProcessingJobDocument).where(
                    SecFilingProcessingJobDocument.processing_job_id == job_id,
                    SecFilingProcessingJobDocument.cik == identity.cik,
                    SecFilingProcessingJobDocument.accession_number
                    == identity.accession_number,
                    SecFilingProcessingJobDocument.document_name
                    == identity.document_name,
                )
            )
        job.unavailable_filings = [
            *job.unavailable_filings,
            *(
                {
                    "cik": selection.identity.cik,
                    "accession_number": selection.identity.accession_number,
                    "document_name": selection.identity.document_name,
                    "form_type": selection.filing_metadata.form_type,
                    "reason": reason,
                }
                for selection, reason in unavailable
            ),
        ]
        job.selected_document_count -= len(unavailable)
        await self.session.flush()

    async def associate_documents(self, job_id: UUID, documents: Sequence[Any]) -> None:
        """Link selected identities to their shared durable SEC Documents."""

        self._require_running(await self._job_or_raise(job_id))
        for document in documents:
            selected = await self.session.scalar(
                select(SecFilingProcessingJobDocument).where(
                    SecFilingProcessingJobDocument.processing_job_id == job_id,
                    SecFilingProcessingJobDocument.cik == document.cik,
                    SecFilingProcessingJobDocument.accession_number
                    == document.accession_number,
                    SecFilingProcessingJobDocument.document_name
                    == document.document_name,
                )
            )
            if selected is None:
                raise ValueError("Document does not belong to this Selected Filing Set")
            selected.filing_document_id = document.id
        await self.session.flush()

    async def complete(
        self,
        job_id: UUID,
        *,
        selected_document_count: int,
        processed_document_count: int,
        chunk_count: int,
        embedding_count: int,
    ) -> SecFilingProcessingJob:
        """Record a terminal success only after the entire selected set is ready."""

        job = await self._job_or_raise(job_id)
        self._require_running(job)
        selected = list(
            (
                await self.session.execute(
                    select(SecFilingProcessingJobDocument).where(
                        SecFilingProcessingJobDocument.processing_job_id == job_id
                    )
                )
            ).scalars()
        )
        if len(selected) != selected_document_count or any(
            document.filing_document_id is None for document in selected
        ):
            raise ValueError(
                "Cannot complete an SEC Filing Processing Job before its complete "
                "Selected Filing Set is durably associated"
            )
        job.status = SecFilingProcessingJobStatus.COMPLETED
        job.finished_at = datetime.now(timezone.utc)
        job.selected_document_count = selected_document_count
        job.processed_document_count = processed_document_count
        job.chunk_count = chunk_count
        job.embedding_count = embedding_count
        await self.session.flush()
        return job

    async def unsearchable_filings(
        self, research_job_ids: list[UUID], user_id: UUID
    ) -> dict[UUID, UnsearchableFiling]:
        """Read the filing each owned ResearchJob's SEC job could not make searchable.

        Only identifiers are returned, never raw failure text. A malformed saved
        accession is omitted.
        """
        if not research_job_ids:
            return {}
        rows = await self.session.execute(
            select(
                ResearchJob.id,
                self.model.unsearchable_accession,
                self.model.chunking_policy,
            )
            .join(self.model, self.model.id == ResearchJob.sec_filing_processing_job_id)
            .where(
                ResearchJob.id.in_(research_job_ids),
                ResearchJob.user_id == user_id,
                self.model.research_job_id == ResearchJob.id,
                self.model.user_id == user_id,
                self.model.unsearchable_accession.is_not(None),
            )
        )
        filings = {}
        for job_id, accession, policy in rows:
            if not fullmatch(_ACCESSION, accession):
                continue
            policy_name = f"{policy.get('policy_id', '')}/{policy.get('version', '')}"
            if not fullmatch(_POLICY_NAME, policy_name):
                policy_name = "the requested policy"
            filings[job_id] = UnsearchableFiling(accession, policy_name)
        return filings

    async def fail(
        self,
        job_id: UUID,
        error: str,
        *,
        unsearchable_accession: str | None = None,
        unsearchable_cause: UnsearchableFilingCause | None = None,
    ) -> SecFilingProcessingJob:
        """Record a bounded terminal failure without altering shared evidence."""

        job = await self._job_or_raise(job_id)
        self.stage_failure(
            job,
            error,
            unsearchable_accession=unsearchable_accession,
            unsearchable_cause=unsearchable_cause,
        )
        await self.session.flush()
        return job

    def stage_failure(
        self,
        job: SecFilingProcessingJob,
        error: str,
        *,
        unsearchable_accession: str | None = None,
        unsearchable_cause: UnsearchableFilingCause | None = None,
    ) -> None:
        """Mark a loaded, unfinished job failed with bounded detail.

        Raises:
            ValueError: The job is already terminal.
        """
        self._require_unfinished(job)
        job.status = SecFilingProcessingJobStatus.FAILED
        job.finished_at = datetime.now(timezone.utc)
        job.unsearchable_accession = unsearchable_accession
        job.unsearchable_cause = unsearchable_cause
        job.failure_detail = failure_detail_for_storage(
            error, max_length=2000, fallback="Unknown failure"
        )

    async def _job_or_raise(self, job_id: UUID) -> SecFilingProcessingJob:
        job = await self.session.scalar(
            select(self.model).where(self.model.id == job_id).with_for_update()
        )
        if job is None:
            raise ValueError(f"SEC Filing Processing Job {job_id} does not exist")
        return job

    @staticmethod
    def _require_running(job: SecFilingProcessingJob) -> None:
        if job.status is not SecFilingProcessingJobStatus.RUNNING:
            raise ValueError(
                "SEC Filing Processing Job is terminal and cannot be changed"
            )

    @staticmethod
    def _require_unfinished(job: SecFilingProcessingJob) -> None:
        if job.status not in {
            SecFilingProcessingJobStatus.PENDING,
            SecFilingProcessingJobStatus.RUNNING,
        }:
            raise ValueError(
                "SEC Filing Processing Job is terminal and cannot be changed"
            )
