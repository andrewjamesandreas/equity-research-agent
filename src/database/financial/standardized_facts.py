"""Silver layer models for processed and structured financial data."""

import uuid
from datetime import datetime
from typing import Any, TYPE_CHECKING

from sqlalchemy import (
    DateTime,
    Integer,
    Float,
    String,
    func,
    ForeignKey,
    UUID,
    ForeignKeyConstraint,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, declared_attr

from database.base import Base

if TYPE_CHECKING:
    from database.research_jobs.models import ResearchJob


class SilverBase(Base):
    """Essential fields for ALL silver tables across all domains.

    This is the root abstract base for the Silver layer.
    """

    __abstract__ = True

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Lineage: Link to the research job that performed the transformation
    research_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_job.id"), index=True
    )

    @declared_attr
    def research_job(cls) -> Mapped["ResearchJob"]:
        """Dynamic relationship back to the triggering ResearchJob."""
        return relationship("ResearchJob", back_populates=cls.__tablename__)

    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SilverBaseFinancials(SilverBase):
    """Metadata for structured financial reports.

    Adds financial-specific tracking fields like symbol and fiscal year.
    """

    __abstract__ = True

    symbol: Mapped[str] = mapped_column(String(10), index=True)
    period: Mapped[str | None] = mapped_column(String(10))
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    fiscal_period_end: Mapped[datetime] = mapped_column(DateTime)
    filing_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    currency: Mapped[str | None] = mapped_column(String, nullable=True)
    period_basis: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metric_units: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)

    key_line_items: Mapped[dict[str, Any]] = mapped_column(JSONB)
    ancillary_line_items: Mapped[dict[str, Any]] = mapped_column(JSONB)
    mapping_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB)


class SilverIncomeStatement(SilverBaseFinancials):
    """Processed Income Statement data."""

    __tablename__ = "silver_income_statements"


class SilverBalanceSheet(SilverBaseFinancials):
    """Processed Balance Sheet data."""

    __tablename__ = "silver_balance_sheets"


class SilverCashFlowStatement(SilverBaseFinancials):
    """Processed Cash Flow Statement data."""

    __tablename__ = "silver_cash_flow_statements"


class SilverKeyMetrics(SilverBaseFinancials):
    """Processed Key Metrics/Ratios data."""

    __tablename__ = "silver_key_metrics"


class SilverEconomic(SilverBase):
    """
    Standardized Economic data by country.
    """

    __tablename__ = "silver_economic"

    country: Mapped[str] = mapped_column(String, index=True)
    equity_risk_premium: Mapped[float | None] = mapped_column(Float)
    risk_free_rate: Mapped[float | None] = mapped_column(
        Float, comment="10-year government base rate"
    )
    indicators: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    mapping_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB)


class SilverMarketData(SilverBase):
    """
    Standardized market data (Beta, Currency, etc.)
    """

    __tablename__ = "silver_market_data"

    symbol: Mapped[str] = mapped_column(String(10), index=True)
    market_beta: Mapped[float | None] = mapped_column(
        Float, comment="Reported market beta for the stock"
    )
    currency: Mapped[str | None] = mapped_column(
        String, nullable=True, comment="Quote currency when reported by the provider"
    )
    key_market_data: Mapped[dict[str, float] | None] = mapped_column(
        JSONB,
        comment="Key market data such as latest price, last dividend, average volume",
    )
    mapping_metadata: Mapped[dict[str, str] | None] = mapped_column(JSONB)


class SilverTtmSnapshot(Base):
    """Versioned interpretation of exactly one owned Bronze response row/outcome.

    The validated snapshot JSON carries neutral values, definitions, explicit gaps,
    currency and unknown reporting dates. It never replaces the Bronze response.
    """

    __tablename__ = "silver_ttm_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["bronze_snapshot_id", "research_job_id"],
            ["bronze_ttm_snapshots.id", "bronze_ttm_snapshots.research_job_id"],
            name="fk_silver_ttm_owned_bronze",
        ),
        UniqueConstraint(
            "bronze_snapshot_id",
            "catalog_version",
            "source_row_index",
            name="uq_silver_ttm_interpretation",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    research_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_job.id"), index=True
    )
    bronze_snapshot_id: Mapped[int] = mapped_column(Integer)
    catalog_version: Mapped[str] = mapped_column(String)
    source_row_index: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
