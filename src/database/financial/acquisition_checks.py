"""Job-scoped upstream check history for selected financial evidence."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class FinancialAcquisitionCheck(Base):
    """One selected category's successful upstream check or unchanged reuse."""

    __tablename__ = "financial_acquisition_checks"
    __table_args__ = (
        UniqueConstraint(
            "research_job_id", "category", "symbol", name="uq_financial_check_selection"
        ),
        CheckConstraint(
            "category IN ('statement_history', 'quote', 'peer_set', 'ttm')",
            name="ck_financial_check_category",
        ),
        CheckConstraint(
            "content_changed_at <= checked_at AND (reporting_period_changed_at IS NULL OR reporting_period_changed_at <= checked_at)",
            name="ck_financial_check_times",
        ),
        Index(
            "ix_financial_check_reuse", "provider", "category", "symbol", "checked_at"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    research_job_id: Mapped[UUID] = mapped_column(
        ForeignKey("financial_acquisitions.research_job_id")
    )
    provider: Mapped[str] = mapped_column(String)
    category: Mapped[str] = mapped_column(String)
    symbol: Mapped[str] = mapped_column(String(32))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content_digest: Mapped[str] = mapped_column(String(64))
    content_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reporting_periods: Mapped[list[str]] = mapped_column(JSONB)
    reporting_period_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    latest_filing_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_check_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("financial_acquisition_checks.id")
    )
