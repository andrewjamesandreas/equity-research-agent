"""Gold financial publication storage; its PostgreSQL guards live in migrations."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class GoldFinancialAnalysisSet(Base):
    """One immutable complete financial snapshot, owned through its acquisition."""

    __tablename__ = "gold_financial_analysis_sets"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    research_job_id: Mapped[UUID] = mapped_column(
        ForeignKey("financial_acquisitions.research_job_id"), unique=True
    )
    snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)
    snapshot_digest: Mapped[str] = mapped_column(String(64))
    references: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
