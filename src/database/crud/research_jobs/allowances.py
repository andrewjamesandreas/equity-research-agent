"""Atomic allowance accounting for accepted ResearchJobs."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchAllowanceEvent,
    UserRunQuota,
)


class ResearchAllowanceExhausted(ValueError):
    """The account has no provisioned allowance available for a new job."""


@dataclass(frozen=True)
class ResearchAllowance:
    run_limit: int
    runs_consumed: int
    remaining: int


class ResearchAllowanceRepository:
    """Caller owns commit; user row locks serialise admission and adjustments."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_account(self, user_id: UUID) -> None:
        account = await self.session.scalar(
            select(UserTable.id).where(UserTable.id == user_id).with_for_update()
        )
        if account is None:
            raise LookupError("Research account does not exist")

    async def get(self, user_id: UUID) -> ResearchAllowance:
        quota = await self.session.get(UserRunQuota, user_id, populate_existing=True)
        if quota is None:
            return ResearchAllowance(run_limit=0, runs_consumed=0, remaining=0)
        return ResearchAllowance(
            run_limit=quota.run_limit,
            runs_consumed=quota.runs_consumed,
            remaining=max(0, quota.run_limit - quota.runs_consumed),
        )

    async def charge(self, user_id: UUID, research_job_id: UUID) -> None:
        """Consume once in the job acceptance transaction after lock_account."""
        quota = await self.session.get(UserRunQuota, user_id, populate_existing=True)
        if quota is None or quota.runs_consumed >= quota.run_limit:
            raise ResearchAllowanceExhausted("No research allowance remaining")
        quota.runs_consumed += 1
        self.session.add(
            ResearchAllowanceEvent(
                user_id=user_id,
                research_job_id=research_job_id,
                delta=-1,
                reason="Accepted ResearchJob",
                operator="submission",
            )
        )
        await self.session.flush()

    async def adjust(
        self, user_id: UUID, *, delta: int, reason: str, operator: str
    ) -> ResearchAllowance:
        """Change total granted units without changing accepted-job history."""
        if delta == 0 or not reason.strip() or not operator.strip():
            raise ValueError("A nonzero adjustment, reason and operator are required")
        if len(reason) > 500 or len(operator) > 100:
            raise ValueError("Adjustment reason or operator is too long")
        await self.lock_account(user_id)
        quota = await self.session.get(UserRunQuota, user_id, populate_existing=True)
        if quota is None:
            quota = UserRunQuota(user_id=user_id, run_limit=0, runs_consumed=0)
            self.session.add(quota)
        if quota.run_limit + delta < 0:
            raise ValueError("Total granted allowance cannot be negative")
        quota.run_limit += delta
        self.session.add(
            ResearchAllowanceEvent(
                user_id=user_id,
                delta=delta,
                reason=reason.strip(),
                operator=operator.strip(),
            )
        )
        await self.session.flush()
        return await self.get(user_id)
