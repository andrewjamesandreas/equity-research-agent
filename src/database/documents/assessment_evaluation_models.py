"""Evaluation-owned snapshots of assessment experiments and their checkpoints."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class AssessmentEvaluationRun(Base):
    __tablename__ = "assessment_evaluation_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'reviewing', 'complete', 'failed')",
            name="assessment_evaluation_run_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    parent_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("assessment_evaluation_runs.id"), nullable=True
    )
    comparison_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("assessment_evaluation_runs.id"), nullable=True
    )
    configuration_id: Mapped[str] = mapped_column(String, nullable=False)
    configuration_version: Mapped[str] = mapped_column(String, nullable=False)
    configuration_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    benchmark_id: Mapped[str] = mapped_column(String, nullable=False)
    benchmark_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    method_version: Mapped[str] = mapped_column(String, nullable=False)
    method_description: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class AssessmentEvaluationCase(Base):
    __tablename__ = "assessment_evaluation_cases"
    __table_args__ = (
        UniqueConstraint("run_id", "case_id"),
        UniqueConstraint("run_id", "case_order"),
        UniqueConstraint("id", "output_digest"),
        CheckConstraint("case_order >= 0", name="assessment_evaluation_case_order"),
        CheckConstraint(
            "status IN ('pending', 'completed', 'failed')",
            name="assessment_evaluation_case_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("assessment_evaluation_runs.id", ondelete="CASCADE"), nullable=False
    )
    case_id: Mapped[str] = mapped_column(String, nullable=False)
    case_order: Mapped[int] = mapped_column(Integer, nullable=False)
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    output_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AssessmentEvaluationAttempt(Base):
    __tablename__ = "assessment_evaluation_attempts"
    __table_args__ = (
        UniqueConstraint("case_record_id", "phase", "attempt_order"),
        CheckConstraint(
            "attempt_order > 0", name="assessment_evaluation_attempt_order"
        ),
        CheckConstraint(
            "phase IN ('assessment', 'review')",
            name="assessment_evaluation_attempt_phase",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_record_id: Mapped[UUID] = mapped_column(
        ForeignKey("assessment_evaluation_cases.id", ondelete="CASCADE"), nullable=False
    )
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    attempt_order: Mapped[int] = mapped_column(Integer, nullable=False)
    invocation_id: Mapped[UUID] = mapped_column(nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)


class AssessmentEvaluationReview(Base):
    __tablename__ = "assessment_evaluation_reviews"
    __table_args__ = (
        ForeignKeyConstraint(
            ["case_record_id", "output_digest"],
            [
                "assessment_evaluation_cases.id",
                "assessment_evaluation_cases.output_digest",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint("case_record_id", "review_order"),
        CheckConstraint("review_order > 0", name="assessment_evaluation_review_order"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_record_id: Mapped[UUID] = mapped_column(nullable=False)
    review_order: Mapped[int] = mapped_column(Integer, nullable=False)
    output_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    rubric_version: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AssessmentEvaluationSummary(Base):
    __tablename__ = "assessment_evaluation_summaries"

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("assessment_evaluation_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
