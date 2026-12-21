"""Durable SEC retrieval evaluation runs and terminal question outcomes."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class SecRetrievalEvaluationRun(Base):
    __tablename__ = "sec_retrieval_evaluation_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    identity_digest: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16))
    evaluator_version: Mapped[str] = mapped_column(String(32))
    matching_policy_id: Mapped[str] = mapped_column(String(64))
    matching_policy_version: Mapped[str] = mapped_column(String(32))
    inputs: Mapped[dict] = mapped_column(JSON)
    policy_identities: Mapped[dict] = mapped_column(JSON)
    aggregate_metrics: Mapped[list | None] = mapped_column(JSON, nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class SecRetrievalQuestionResult(Base):
    __tablename__ = "sec_retrieval_question_results"
    __table_args__ = (UniqueConstraint("run_id", "question_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("sec_retrieval_evaluation_runs.id"))
    question_id: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String(16))
    rankings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    metrics: Mapped[list | None] = mapped_column(JSON, nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    finished_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
