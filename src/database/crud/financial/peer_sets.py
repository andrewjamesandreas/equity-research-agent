"""Caller-committed persistence of selected, job-scoped peer evidence."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_payloads import DurablePeerSetPayload, RawPeerSetPayload
from database.financial.peer_sets import BronzePeerSet
from database.research_jobs.models import ResearchJob, Status


class BronzePeerSetRepository:
    """Retain the first selected response; never replace evidence on redelivery."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_research_job(
        self, research_job_id: UUID
    ) -> DurablePeerSetPayload | None:
        """Return detached evidence scoped to the exact ResearchJob identity."""
        result = await self._session.execute(
            select(BronzePeerSet).where(
                BronzePeerSet.research_job_id == research_job_id
            )
        )
        row = result.scalar_one_or_none()
        return None if row is None else DurablePeerSetPayload.model_validate(row)

    async def validate_subject(
        self, research_job_id: UUID, subject_symbol: str
    ) -> None:
        """Reject a missing job or a request for another subject before HTTP work."""
        job = await self._session.get(ResearchJob, research_job_id)
        self._validate_job_subject(job, subject_symbol)

    async def save_for_research_job(
        self, research_job_id: UUID, payload: RawPeerSetPayload
    ) -> DurablePeerSetPayload:
        """Select evidence under the job lock; the caller owns commit/rollback.

        Repeated or concurrent saves recover the original response, not the
        incoming response. New evidence requires an active matching job. Reads
        and reuse of already selected evidence remain valid for terminal jobs.
        """
        result = await self._session.execute(
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id)
            .with_for_update()
        )
        job = result.scalar_one_or_none()
        self._validate_job_subject(job, payload.subject_symbol)
        existing = await self.get_for_research_job(research_job_id)
        if existing is not None:
            if (existing.provider, existing.subject_symbol) != (
                payload.provider,
                payload.subject_symbol,
            ):
                raise ValueError("Peer Set selection conflicts with saved evidence")
            return existing
        if job is None or job.status not in Status.ACTIVE:
            raise ValueError("New Peer Set evidence requires an active ResearchJob")
        row = BronzePeerSet(
            research_job_id=research_job_id,
            **payload.model_dump(),
        )
        self._session.add(row)
        await self._session.flush()
        return DurablePeerSetPayload.model_validate(row)

    @staticmethod
    def _validate_job_subject(job: ResearchJob | None, subject_symbol: str) -> None:
        if job is None:
            raise ValueError("ResearchJob does not exist")
        if job.ticker.strip().upper() != subject_symbol.strip().upper():
            raise ValueError("Peer Set subject does not match its ResearchJob")
