"""Bronze layer models for raw data ingestion from financial data sources."""

import uuid
from datetime import datetime
from typing import Any, TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UUID,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, declared_attr

from database.base import Base

if TYPE_CHECKING:
    from database.research_jobs.models import ResearchJob


class BronzeBase(Base):
    """Essential fields for ALL raw data ingestion across all domains.

    This is the root abstract base for the Bronze layer.
    """

    __abstract__ = True

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Lineage: Link to the research job that triggered this ingestion
    research_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_job.id"), index=True, nullable=True
    )

    @declared_attr
    def research_job(cls) -> Mapped["ResearchJob | None"]:
        """Dynamic relationship back to the triggering ResearchJob."""
        return relationship("ResearchJob", back_populates=cls.__tablename__)

    raw_data: Mapped[Any] = mapped_column(JSONB)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class BronzeProviderPayload(BronzeBase):
    """Raw provider endpoint payload captured before domain standardization."""

    __tablename__ = "bronze_provider_payloads"
    __table_args__ = (
        UniqueConstraint(
            "id", "research_job_id", name="uq_bronze_provider_payload_job"
        ),
    )

    provider: Mapped[str] = mapped_column(String, index=True)
    domain: Mapped[str] = mapped_column(String, index=True)
    dataset: Mapped[str] = mapped_column(String, index=True)
    request_params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    symbol: Mapped[str | None] = mapped_column(String(10), index=True, nullable=True)
    country: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_provider_payload_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "bronze_provider_payloads.id", name="fk_bronze_payload_original_source"
        ),
        nullable=True,
    )


class BronzeTtmSnapshot(Base):
    """One subject or peer's unchanged TTM response or failed request outcome."""

    __tablename__ = "bronze_ttm_snapshots"
    __table_args__ = (
        UniqueConstraint("id", "research_job_id", name="uq_bronze_ttm_snapshot_job"),
        CheckConstraint(
            "status IN ('success', 'unavailable', 'request_failed')",
            name="ck_ttm_snapshot_status",
        ),
        CheckConstraint(
            "((status IN ('success', 'unavailable') AND failure_kind IS NULL "
            "AND retryable IS NULL AND http_status = 200 AND observed_at IS NOT NULL "
            "AND raw_data IS NOT NULL) OR "
            "(status = 'request_failed' AND retryable IS NOT NULL AND "
            "((failure_kind = 'http' AND http_status BETWEEN 400 AND 599 "
            "AND observed_at IS NOT NULL) OR "
            "(failure_kind = 'transport' AND http_status IS NULL "
            "AND observed_at IS NULL AND raw_data IS NULL)))) IS TRUE",
            name="ck_ttm_snapshot_outcome",
        ),
        CheckConstraint(
            "status != 'unavailable' OR raw_data = '[]'::jsonb",
            name="ck_ttm_snapshot_unavailable",
        ),
        CheckConstraint(
            "status != 'success' OR "
            "(jsonb_typeof(raw_data) = 'array' AND raw_data != '[]'::jsonb)",
            name="ck_ttm_snapshot_success",
        ),
        CheckConstraint(
            "observed_at IS NULL OR observed_at >= requested_at",
            name="ck_ttm_snapshot_observation",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    research_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_job.id"), index=True
    )
    provider: Mapped[str] = mapped_column(String)
    dataset: Mapped[str] = mapped_column(String)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    request_params: Mapped[dict[str, str]] = mapped_column(JSONB)
    source_ttm_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("bronze_ttm_snapshots.id", name="fk_source_ttm_snapshot_id")
    )
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String)
    raw_data: Mapped[Any | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    failure_kind: Mapped[str | None] = mapped_column(String)
    http_status: Mapped[int | None] = mapped_column(Integer)
    retryable: Mapped[bool | None] = mapped_column(Boolean)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
