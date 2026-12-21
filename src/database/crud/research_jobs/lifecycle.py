"""Every ResearchJob status transition, staged in the caller's transaction.

`ResearchJobLifecycle` is the only writer of `ResearchJob.status`. Each method
is one named transition. It locks the ResearchJob before reading anything that
decides the transition, as memo selection does, and removes memo-interruption
recovery state whenever a job concludes. The caller commits.

| Transition | From | To |
| --- | --- | --- |
| `start` | pending or running, without an interruption | running |
| `fail_unsupported_workflow` | pending or running | failed |
| `fail_dispatch` | pending or running | failed |
| `conclude_insufficient_evidence` | pending or running, unclaimed | insufficient_evidence |
| `fail_preparation` | pending or running, unclaimed | failed |
| `fail_sec_preparation` | pending or running, unclaimed | failed |
| `complete_memo` | pending or running, under the memo claim | completed |
| `fail_memo` | pending or running, under the memo claim | failed |
| `abandon_sec_processing_job` | pending or running, unclaimed | failed |

"Unclaimed" means no memo run is selected and no interruption is recorded, so
preparation still has authority over the job.
"""

from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.research_jobs.models import (
    EXECUTABLE_WORKFLOW_VERSION,
    FAILURE_DETAIL_MAX_LENGTH,
    MEMO_WORKFLOW_VERSIONS,
    ResearchJob,
    ResearchJobFailureCause,
    Status,
)
from database.failure_details import failure_detail_for_storage
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
    UnsearchableFilingCause,
)
from database.research_memo.models import ResearchMemoInterruption, ResearchMemoRun

_STANDALONE_WORKER_STOPPED = (
    "The worker processing this job stopped before it finished. "
    "Submit a new SEC filing processing job."
)
_RESEARCH_WORKER_STOPPED = (
    "The worker preparing SEC evidence stopped before it finished. "
    "Start a new research job."
)


def saved_failure_detail(cause: ResearchJobFailureCause, detail: str) -> str:
    """Return the internal failure detail saved with a failed ResearchJob.

    NUL characters are removed, API keys in URL query strings are redacted,
    blank text is replaced by the cause, and longer text is cut to
    `FAILURE_DETAIL_MAX_LENGTH` characters. The detail is never shown to users.
    """
    return failure_detail_for_storage(
        detail, max_length=FAILURE_DETAIL_MAX_LENGTH, fallback=cause.value
    )


def _error_detail(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


class ResearchJobLifecycle:
    """Stage ResearchJob status transitions in the caller's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def start(self, research_job_id: UUID, *, worker_parser: str | None) -> bool:
        """Mark an active initial delivery running and record its filing parser.

        A job with a recorded interruption stays for its memo-only delivery.

        Returns:
            Whether the job was active without an interruption and is now running.
        """
        result = await self.session.execute(
            update(ResearchJob)
            .where(
                ResearchJob.id == research_job_id,
                ResearchJob.status.in_(Status.ACTIVE),
                ~select(ResearchMemoInterruption.research_job_id)
                .where(ResearchMemoInterruption.research_job_id == ResearchJob.id)
                .exists(),
            )
            .values(status=Status.RUNNING, worker_parser_version=worker_parser)
            .returning(ResearchJob.id)
        )
        return result.scalar_one_or_none() is not None

    async def fail_unsupported_workflow(
        self, research_job_id: UUID, reason: str
    ) -> bool:
        """Fail an active job that startup refused to run.

        Returns:
            Whether the job was active and is now failed.
        """
        job = await self._lock(research_job_id)
        if job is None or job.status not in Status.ACTIVE:
            return False
        await self._conclude_failed(
            job, ResearchJobFailureCause.UNSUPPORTED_LEGACY_JOB, reason
        )
        return True

    async def fail_dispatch(self, research_job_id: UUID, error: BaseException) -> bool:
        """Fail an accepted job whose upload or queue dispatch failed.

        Returns:
            Whether the job was active and is now failed.
        """
        job = await self._lock(research_job_id)
        if job is None or job.status not in Status.ACTIVE:
            return False
        await self._conclude_failed(
            job, ResearchJobFailureCause.DISPATCH_FAILED, _error_detail(error)
        )
        return True

    async def conclude_insufficient_evidence(
        self, research_job_id: UUID, owner_id: UUID
    ) -> bool:
        """Conclude an owned `financial_memo/v2` job that no source can support.

        Returns:
            Whether the job was the owner's, active and unclaimed, and now has
            insufficient evidence.
        """
        job = await self._lock(research_job_id)
        if (
            job is None
            or job.user_id != owner_id
            or job.workflow_version != EXECUTABLE_WORKFLOW_VERSION
            or not await self._preparation_has_authority(job)
        ):
            return False
        await self._remove_recovery_state(job)
        job.status = Status.INSUFFICIENT_EVIDENCE
        await self.session.flush()
        return True

    async def fail_preparation(
        self, research_job_id: UUID, error: BaseException
    ) -> bool:
        """Fail an unclaimed job whose financial or assessment preparation failed.

        Returns:
            Whether the job was active and unclaimed and is now failed.
        """
        job = await self._lock(research_job_id)
        if job is None or not await self._preparation_has_authority(job):
            return False
        await self._conclude_failed(
            job, ResearchJobFailureCause.PREPARATION_FAILED, _error_detail(error)
        )
        return True

    async def fail_sec_preparation(
        self, research_job_id: UUID, error: BaseException
    ) -> bool:
        """Fail an unclaimed job whose SEC preparation raised `error`.

        The cause comes from the job's own SEC Filing Processing Job: an
        unavailable or unsearchable filing, another SEC job failure or an empty
        Selected Filing Set. Otherwise preparation failed for another reason.

        Returns:
            Whether the job was active and unclaimed and is now failed.
        """
        job = await self._lock(research_job_id)
        if job is None or not await self._preparation_has_authority(job):
            return False
        cause = await self._sec_preparation_cause(job)
        await self._conclude_failed(job, cause, _error_detail(error))
        return True

    async def complete_memo(self, research_job_id: UUID) -> None:
        """Complete a job whose memo was flushed under its claim.

        The memo guard requires an active job, so the caller flushes the memo
        first and completes its job in the same transaction.

        Raises:
            ValueError: The job is missing or no longer active.
        """
        job = await self._lock_active(research_job_id)
        await self._remove_recovery_state(job)
        job.status = Status.COMPLETED
        await self.session.flush()

    async def fail_memo(self, research_job_id: UUID, detail: str) -> None:
        """Fail a job whose memo writer failure was recorded under its claim.

        Raises:
            ValueError: The job is missing or no longer active.
        """
        job = await self._lock_active(research_job_id)
        await self._conclude_failed(job, ResearchJobFailureCause.MEMO_FAILED, detail)

    async def abandon_sec_processing_job(self, sec_job_id: UUID) -> bool:
        """Fail a running SEC job, and the ResearchJob it serves, for an operator.

        The operator has confirmed the job's worker exited. A ResearchJob's own
        SEC job fails together with its active, unclaimed ResearchJob, which is
        locked first, as SEC preparation locks it. Its redelivery then stops
        waiting for the SEC job. A terminal ResearchJob is left unchanged.

        Returns:
            Whether the SEC job was running and is now failed. False leaves both
            records unchanged.
        """
        research_job_id = await self._sec_job_owner(sec_job_id)
        research_job = (
            None if research_job_id is None else await self._lock(research_job_id)
        )
        sec_job = await self._lock_running_sec_job(sec_job_id)
        if sec_job is None:
            return False
        sec_jobs = SecFilingProcessingJobRepository(self.session)
        if research_job_id is None:
            sec_jobs.stage_failure(sec_job, _STANDALONE_WORKER_STOPPED)
            return True
        if research_job is not None and research_job.status in Status.ACTIVE:
            if not await self._preparation_has_authority(research_job):
                return False
            await self._conclude_failed(
                research_job,
                ResearchJobFailureCause.WORKER_STOPPED,
                f"An operator failed SEC Filing Processing Job {sec_job_id} "
                "after confirming its worker stopped.",
            )
        sec_jobs.stage_failure(sec_job, _RESEARCH_WORKER_STOPPED)
        return True

    async def _lock(self, research_job_id: UUID) -> ResearchJob | None:
        return await self.session.scalar(
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def _lock_active(self, research_job_id: UUID) -> ResearchJob:
        """Lock a job that its caller's claim requires to be active, or raise."""
        job = await self._lock(research_job_id)
        if job is None or job.status not in Status.ACTIVE:
            raise ValueError(f"ResearchJob {research_job_id} is not active")
        return job

    async def _preparation_has_authority(self, job: ResearchJob) -> bool:
        """Check that a locked, active job has no selected memo or interruption.

        Memo selection takes the job lock, so a concurrent claimant either sees
        this transition or has handed authority to the memo runner before this
        fresh read. A selected run keeps authority through cancellation and
        expired claims; an interruption keeps the job for memo-only recovery.
        """
        if job.status not in Status.ACTIVE:
            return False
        if job.workflow_version not in MEMO_WORKFLOW_VERSIONS:
            return True
        selected = await self.session.scalar(
            select(ResearchMemoRun.id).where(ResearchMemoRun.research_job_id == job.id)
        )
        interrupted = await self.session.get(ResearchMemoInterruption, job.id)
        return selected is None and interrupted is None

    async def _sec_preparation_cause(self, job: ResearchJob) -> ResearchJobFailureCause:
        """Classify an SEC preparation failure from the job's own SEC job."""
        sec_job = await self.session.scalar(
            select(SecFilingProcessingJob).where(
                SecFilingProcessingJob.id == job.sec_filing_processing_job_id,
                SecFilingProcessingJob.research_job_id == job.id,
            )
        )
        if sec_job is None:
            return ResearchJobFailureCause.PREPARATION_FAILED
        if sec_job.unsearchable_cause == UnsearchableFilingCause.SEC_UNAVAILABLE:
            return ResearchJobFailureCause.SEC_UNAVAILABLE
        if sec_job.unsearchable_accession is not None:
            return ResearchJobFailureCause.SEC_FILING_UNSEARCHABLE
        if sec_job.status == SecFilingProcessingJobStatus.FAILED or (
            sec_job.status == SecFilingProcessingJobStatus.COMPLETED
            and sec_job.selected_document_count == 0
        ):
            return ResearchJobFailureCause.SEC_PREPARATION_FAILED
        return ResearchJobFailureCause.PREPARATION_FAILED

    async def _sec_job_owner(self, sec_job_id: UUID) -> UUID | None:
        return await self.session.scalar(
            select(SecFilingProcessingJob.research_job_id).where(
                SecFilingProcessingJob.id == sec_job_id
            )
        )

    async def _lock_running_sec_job(
        self, sec_job_id: UUID
    ) -> SecFilingProcessingJob | None:
        """Lock the SEC job, returning it only while it is running."""
        sec_job = await self.session.scalar(
            select(SecFilingProcessingJob)
            .where(SecFilingProcessingJob.id == sec_job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            sec_job is None
            or sec_job.status is not SecFilingProcessingJobStatus.RUNNING
        ):
            return None
        return sec_job

    async def _conclude_failed(
        self, job: ResearchJob, cause: ResearchJobFailureCause, detail: str
    ) -> None:
        await self._remove_recovery_state(job)
        job.status = Status.FAILED
        job.failure_cause = cause
        job.failure_detail = saved_failure_detail(cause, detail)
        await self.session.flush()

    async def _remove_recovery_state(self, job: ResearchJob) -> None:
        """Delete memo-interruption recovery state for a concluding job."""
        await self.session.execute(
            delete(ResearchMemoInterruption).where(
                ResearchMemoInterruption.research_job_id == job.id
            )
        )
