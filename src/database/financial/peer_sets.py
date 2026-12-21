"""Unchanged provider Peer Set evidence selected for a ResearchJob."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class BronzePeerSet(Base):
    """One selected raw peer response per job, independent of financial periods."""

    __tablename__ = "bronze_peer_sets"
    __table_args__ = (
        UniqueConstraint("research_job_id", name="uq_bronze_peer_set_research_job"),
        UniqueConstraint("id", "research_job_id", name="uq_bronze_peer_set_job"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    research_job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("research_job.id"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String, nullable=False)
    dataset: Mapped[str] = mapped_column(String, nullable=False)
    subject_symbol: Mapped[str] = mapped_column(String(10), index=True, nullable=False)
    request_params: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    source_peer_set_id: Mapped[int | None] = mapped_column(
        ForeignKey("bronze_peer_sets.id", name="fk_source_peer_set_id")
    )
    raw_data: Mapped[object] = mapped_column(JSONB, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
