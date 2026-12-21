"""Operator control over admission of new work during releases."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.research_jobs.models import ResearchJob, ResearchSubmissionControl, Status
from database.crud.research_memo.memo_interruptions import MemoInterruptionRepository
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
)

_CONTROL_ID = 1


class ResearchSubmissionsPaused(RuntimeError):
    """An operator has paused new ResearchJobs and SEC filing processing jobs."""


@dataclass(frozen=True)
class SubmissionControlState:
    paused: bool
    reason: str | None
    changed_by: str | None
    changed_at: datetime | None


@dataclass(frozen=True)
class ActiveResearchJob:
    id: UUID
    ticker: str
    status: str
    last_updated: datetime


@dataclass(frozen=True)
class ActiveSecProcessingJob:
    id: UUID
    ticker: str
    status: str
    created_at: datetime


class ResearchSubmissionControlRepository:
    """Caller owns commit; the control row lock orders pauses after admissions."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def require_open(self) -> None:
        """Hold a shared row lock until commit and reject while paused.

        Raises:
            ResearchSubmissionsPaused: If admission is paused.
        """
        paused = await self.session.scalar(
            select(ResearchSubmissionControl.paused)
            .where(ResearchSubmissionControl.id == _CONTROL_ID)
            .with_for_update(read=True)
        )
        if paused:
            raise ResearchSubmissionsPaused("New research is paused")

    async def state(self) -> SubmissionControlState:
        """Return the current switch; an unset switch means admission is open."""
        control = await self.session.get(
            ResearchSubmissionControl, _CONTROL_ID, populate_existing=True
        )
        if control is None:
            return SubmissionControlState(False, None, None, None)
        return SubmissionControlState(
            control.paused, control.reason, control.changed_by, control.changed_at
        )

    async def set_paused(
        self, paused: bool, *, reason: str | None, operator: str
    ) -> SubmissionControlState:
        """Pause or resume admission, waiting for in-flight admissions to commit.

        Raises:
            ValueError: If the operator is blank, or a pause has no reason.
        """
        if not operator.strip() or len(operator) > 100:
            raise ValueError("An operator of at most 100 characters is required")
        if paused and (not reason or not reason.strip()):
            raise ValueError("A pause requires a reason")
        if reason is not None and len(reason) > 500:
            raise ValueError("Pause reason is too long")
        values = {
            "paused": paused,
            "reason": reason if paused else None,
            "changed_by": operator,
            "changed_at": func.now(),
        }
        await self.session.execute(
            insert(ResearchSubmissionControl)
            .values(id=_CONTROL_ID, **values)
            .on_conflict_do_update(index_elements=["id"], set_=values)
        )
        return await self.state()

    async def active_jobs(self) -> list[ActiveResearchJob]:
        """Return accepted ResearchJobs a release must not interrupt, oldest first.

        An interrupted memo keeps its job `running` until someone resumes it.
        Unless its resume is queued or a writer holds its claim, it has no work
        to interrupt, including a resume whose delivery deadline has passed.
        """
        rows = await self.session.execute(
            select(
                ResearchJob.id,
                ResearchJob.ticker,
                ResearchJob.status,
                ResearchJob.last_updated,
            )
            .where(ResearchJob.status.in_(Status.ACTIVE))
            .order_by(ResearchJob.last_updated)
        )
        jobs = [ActiveResearchJob(*row) for row in rows]
        recoveries = await MemoInterruptionRepository(self.session).states(
            [job.id for job in jobs if job.status == Status.RUNNING]
        )
        return [
            job for job in jobs if recoveries.get(job.id, ("queued",))[0] == "queued"
        ]

    async def active_sec_processing_jobs(self) -> list[ActiveSecProcessingJob]:
        """Return standalone SEC filing processing jobs a release must not interrupt.

        A ResearchJob's own SEC job is covered by that ResearchJob. A pending
        standalone job counts because a worker may claim it during shutdown.
        """
        rows = await self.session.execute(
            select(
                SecFilingProcessingJob.id,
                SecFilingProcessingJob.ticker,
                SecFilingProcessingJob.status,
                SecFilingProcessingJob.created_at,
            )
            .where(
                SecFilingProcessingJob.research_job_id.is_(None),
                SecFilingProcessingJob.status.in_(
                    [
                        SecFilingProcessingJobStatus.PENDING,
                        SecFilingProcessingJobStatus.RUNNING,
                    ]
                ),
            )
            .order_by(SecFilingProcessingJob.created_at)
        )
        return [ActiveSecProcessingJob(*row) for row in rows]
