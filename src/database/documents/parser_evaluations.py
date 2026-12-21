"""Durable checkpoints for local SEC parser evaluations."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class ParserEvaluationRun(Base):
    __tablename__ = "sec_parser_evaluation_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    change: Mapped[str] = mapped_column(Text)
    identity: Mapped[dict] = mapped_column(JSON)
    identity_digest: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16))
    training: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    test: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ParserEvaluationComparison(Base):
    __tablename__ = "sec_parser_evaluation_comparisons"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(
        ForeignKey("sec_parser_evaluation_runs.id")
    )
    baseline_id: Mapped[UUID] = mapped_column(
        ForeignKey("sec_parser_evaluation_runs.id")
    )
    target: Mapped[str] = mapped_column(Text)
    # Commit measured as the baseline. Null for comparisons recorded before it was kept.
    baseline_revision: Mapped[str | None] = mapped_column(String(40))
    verdict: Mapped[str] = mapped_column(String(32))
    compared_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
