import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, TYPE_CHECKING

from sqlalchemy import (
    DateTime,
    Integer,
    String,
    UniqueConstraint,
    func,
    ForeignKey,
    UUID,
)
from sqlalchemy.types import JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base

if TYPE_CHECKING:
    from database.research_jobs.models import ResearchJob


class ManifestStatus(StrEnum):
    """Valid status for API calls"""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"


class DataCategory(StrEnum):
    """The type of data extracted"""

    FINANCIAL = "financial"
    NEWS = "news"
    ECONOMIC = "economic"
    SOCIAL = "social"


class Manifest(Base):
    """Metadata store for api calls"""

    __tablename__ = "manifest"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # ForeignKey to ResearchJob
    research_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_job.id"), index=True
    )

    ticker: Mapped[str] = mapped_column(String(10), index=True)
    source: Mapped[str] = mapped_column(String(30))
    endpoint: Mapped[str] = mapped_column(String(100))
    data_type: Mapped[DataCategory] = mapped_column(String(20))
    status: Mapped[ManifestStatus] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_fetched: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now()
    )
    request_meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True)

    # Relationship back to the owner
    research_job: Mapped["ResearchJob"] = relationship(
        "ResearchJob", back_populates="api_calls"
    )

    __table_args__ = (
        UniqueConstraint(
            "ticker", "source", "endpoint", "created_at", name="_data_identifier"
        ),
    )

    def __repr__(self) -> str:
        return f"<Manifest(ticker: '{self.ticker}', source: '{self.source}', endpoint: '{self.endpoint}')>"
