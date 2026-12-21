"""Durable final unavailability for one ResearchJob."""

from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base

REASON_CHECK_SQL = (
    "reason IN ('missing_coverage', 'credential_failure', 'subscription_excluded', "
    "'access_denied', 'provider_rate_limited', 'provider_service_failure', "
    "'provider_transport', 'provider_deadline')"
)
CATEGORY_CHECK_SQL = "category IN ('statement_history', 'quote', 'peer_set', 'ttm')"


class FinancialUnavailability(Base):
    """Final reason that preparation could not publish financial evidence."""

    __tablename__ = "financial_unavailability"
    __table_args__ = (
        CheckConstraint(REASON_CHECK_SQL, name="ck_financial_unavailability_reason"),
        CheckConstraint(
            CATEGORY_CHECK_SQL, name="ck_financial_unavailability_category"
        ),
        CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 400 AND 599",
            name="ck_financial_unavailability_http_status",
        ),
    )

    research_job_id: Mapped[UUID] = mapped_column(
        ForeignKey("financial_acquisitions.research_job_id"), primary_key=True
    )
    reason: Mapped[str] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(24))
    http_status: Mapped[int | None]
