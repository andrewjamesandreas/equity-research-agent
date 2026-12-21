"""Owned, idempotent Silver persistence for detached TTM snapshot contracts."""

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.standardized_facts.ttm import SavedTtmFactSnapshot, TtmFactSnapshotDraft
from database.financial.standardized_facts import SilverTtmSnapshot


class SilverTtmSnapshotRepository:
    """Persist immutable interpretations; the caller owns the transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def save(
        self, research_job_id: UUID, draft: TtmFactSnapshotDraft
    ) -> SavedTtmFactSnapshot:
        """Reuse one catalog interpretation, rejecting conflicting content."""
        draft = TtmFactSnapshotDraft.model_validate(draft, strict=True)
        statement = (
            insert(SilverTtmSnapshot)
            .values(
                research_job_id=research_job_id,
                bronze_snapshot_id=draft.bronze_snapshot_id,
                catalog_version=draft.catalog_version,
                source_row_index=draft.source_row_index,
                snapshot=draft.model_dump(mode="json"),
            )
            .on_conflict_do_nothing(constraint="uq_silver_ttm_interpretation")
        )
        await self.session.execute(statement)
        row = await self.session.scalar(
            select(SilverTtmSnapshot).where(
                SilverTtmSnapshot.research_job_id == research_job_id,
                SilverTtmSnapshot.bronze_snapshot_id == draft.bronze_snapshot_id,
                SilverTtmSnapshot.catalog_version == draft.catalog_version,
                SilverTtmSnapshot.source_row_index == draft.source_row_index,
            )
        )
        if row is None or row.snapshot != draft.model_dump(mode="json"):
            raise ValueError("TTM catalog interpretation conflicts with saved evidence")
        return self._read(row)

    async def list_for_research_job(
        self, research_job_id: UUID
    ) -> list[SavedTtmFactSnapshot]:
        """Return only this job's interpretations, with all original source positions."""
        rows = await self.session.scalars(
            select(SilverTtmSnapshot)
            .where(
                SilverTtmSnapshot.research_job_id == research_job_id,
            )
            .order_by(SilverTtmSnapshot.id)
        )
        return [self._read(row) for row in rows]

    @staticmethod
    def _read(row: SilverTtmSnapshot) -> SavedTtmFactSnapshot:
        snapshot = SavedTtmFactSnapshot.model_validate_json(
            json.dumps(
                {
                    **row.snapshot,
                    "id": row.id,
                    "research_job_id": str(row.research_job_id),
                }
            )
        )
        if (
            snapshot.bronze_snapshot_id,
            snapshot.catalog_version,
            snapshot.source_row_index,
        ) != (
            row.bronze_snapshot_id,
            row.catalog_version,
            row.source_row_index,
        ):
            raise ValueError("TTM snapshot does not match its durable lineage")
        return snapshot
