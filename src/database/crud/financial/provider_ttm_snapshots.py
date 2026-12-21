"""ResearchJob-scoped retention of unchanged subject and peer TTM evidence."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_payloads import DurableTtmSnapshot, RawTtmSnapshot
from database.financial.provider_payloads import BronzeTtmSnapshot


class BronzeTtmSnapshotRepository:
    """Append acquisition outcomes without choosing or reusing evidence."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def save(
        self, research_job_id: UUID, snapshot: RawTtmSnapshot
    ) -> DurableTtmSnapshot:
        """Flush one response; the caller owns commit and transaction lifetime."""
        row = BronzeTtmSnapshot(
            research_job_id=research_job_id, **snapshot.model_dump(mode="python")
        )
        self.session.add(row)
        await self.session.flush()
        return DurableTtmSnapshot.model_validate(row)

    async def list_for_research_job(
        self, research_job_id: UUID
    ) -> list[DurableTtmSnapshot]:
        """Return detached outcomes in acquisition order for exactly one job."""
        rows = await self.session.scalars(
            select(BronzeTtmSnapshot)
            .where(BronzeTtmSnapshot.research_job_id == research_job_id)
            .order_by(BronzeTtmSnapshot.id)
        )
        return [DurableTtmSnapshot.model_validate(row) for row in rows]
