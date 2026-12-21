"""Durable policy and acquisition selections for one ResearchJob."""

from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, CreatedAtMixin


class FinancialAcquisition(Base, CreatedAtMixin):
    """One pinned acquisition policy per ResearchJob."""

    __tablename__ = "financial_acquisitions"
    __table_args__ = (
        UniqueConstraint("id", name="uq_financial_acquisition_id"),
        CheckConstraint(
            "peer_set_id IS NULL OR peer_set_failure IS NULL",
            name="ck_financial_peer_outcome",
        ),
        ForeignKeyConstraint(
            ["peer_set_id", "research_job_id"],
            ["bronze_peer_sets.id", "bronze_peer_sets.research_job_id"],
            name="fk_financial_acquisition_owned_peers",
        ),
    )

    research_job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("research_job.id"), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), default=uuid4)
    policy: Mapped[dict[str, object]] = mapped_column(JSONB)
    peer_set_id: Mapped[int | None] = mapped_column(Integer)
    peer_set_failure: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True)
    )


class FinancialPayloadSelection(Base, CreatedAtMixin):
    """One successful statement-history or quote selection per job."""

    __tablename__ = "financial_payload_selections"
    __table_args__ = (
        UniqueConstraint(
            "research_job_id", "category", name="uq_financial_payload_category"
        ),
        UniqueConstraint(
            "id", "research_job_id", name="uq_financial_payload_selection_job"
        ),
        CheckConstraint(
            "category IN ('statement_history', 'quote')",
            name="ck_financial_payload_category",
        ),
        CheckConstraint(
            "payload_count > 0 AND (category != 'quote' OR payload_count = 1)",
            name="ck_financial_payload_count",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    research_job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("financial_acquisitions.research_job_id")
    )
    category: Mapped[str] = mapped_column(String)
    payload_count: Mapped[int] = mapped_column(Integer)


class FinancialPayloadSelectionMember(Base):
    """Retain exactly owned Bronze payloads belonging to a saved selection."""

    __tablename__ = "financial_payload_selection_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["selection_id", "research_job_id"],
            [
                "financial_payload_selections.id",
                "financial_payload_selections.research_job_id",
            ],
            name="fk_financial_payload_member_selection",
        ),
        ForeignKeyConstraint(
            ["payload_id", "research_job_id"],
            ["bronze_provider_payloads.id", "bronze_provider_payloads.research_job_id"],
            name="fk_financial_payload_member_owned_bronze",
        ),
    )

    selection_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    research_job_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True))
    payload_id: Mapped[int] = mapped_column(Integer, primary_key=True)


class FinancialTtmSelection(Base, CreatedAtMixin):
    """One requested TTM company, with a pending or selected final outcome."""

    __tablename__ = "financial_ttm_selections"
    __table_args__ = (
        UniqueConstraint("research_job_id", "symbol", name="uq_financial_ttm_company"),
        ForeignKeyConstraint(
            ["bronze_snapshot_id", "research_job_id"],
            ["bronze_ttm_snapshots.id", "bronze_ttm_snapshots.research_job_id"],
            name="fk_financial_ttm_owned_bronze",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    research_job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("financial_acquisitions.research_job_id")
    )
    symbol: Mapped[str] = mapped_column(String(32))
    bronze_snapshot_id: Mapped[int | None] = mapped_column(Integer)
