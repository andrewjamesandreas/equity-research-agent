"""Repository for ResearchJob reads.

Status transitions belong to `database.crud.research_jobs.lifecycle`.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.research_jobs import models as research_job_models
from database.crud.base import SqlAlchemyBaseRepository


class ResearchJobRepository(SqlAlchemyBaseRepository[research_job_models.ResearchJob]):
    """Repository for managing investment research jobs."""

    def __init__(self, session: AsyncSession):
        super().__init__(model=research_job_models.ResearchJob, session=session)

    async def get_by_submission_private(
        self, submission_id: UUID, user_id: UUID
    ) -> research_job_models.ResearchJob | None:
        """Resolve an accepted submission within the requesting account."""
        return await self.session.scalar(
            select(research_job_models.ResearchJob)
            .where(
                research_job_models.ResearchJob.submission_id == submission_id,
                research_job_models.ResearchJob.user_id == user_id,
            )
            .execution_options(populate_existing=True)
        )

    async def get_by_id_private(
        self, research_job_id: UUID, user_id: UUID
    ) -> research_job_models.ResearchJob | None:
        """
        Fetch a research job by its ID, strictly filtered by owner.
        Use this for all API/Client facing requests.
        """
        stmt = select(research_job_models.ResearchJob).where(
            research_job_models.ResearchJob.id == research_job_id,
            research_job_models.ResearchJob.user_id == user_id,
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_by_id_internal(
        self, research_job_id: UUID
    ) -> research_job_models.ResearchJob | None:
        """
        Fetch a research job by its ID without user filtering.
        Use this for internal system tasks (e.g. background worker).
        """
        return await self.get(research_job_id)

    async def get_by_user(self, user_id: UUID) -> list[research_job_models.ResearchJob]:
        """Retrieve all research jobs for a specific user, newest first."""
        stmt = (
            select(research_job_models.ResearchJob)
            .where(research_job_models.ResearchJob.user_id == user_id)
            .order_by(research_job_models.ResearchJob.last_updated.desc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
