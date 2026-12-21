"""Detached memo attempts and append-only reviews of a specific draft."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class MemoEvaluationAttempt(Base):
    """An independent evaluation dispatch tied to an owned source memo."""

    __tablename__ = "memo_evaluation_attempts"
    __table_args__ = (
        UniqueConstraint("id", "source_run_id"),
        UniqueConstraint("id", "draft_digest"),
        ForeignKeyConstraint(
            ["baseline_id", "source_run_id"],
            ["memo_evaluation_attempts.id", "memo_evaluation_attempts.source_run_id"],
        ),
        ForeignKeyConstraint(
            ["retry_of", "source_run_id"],
            ["memo_evaluation_attempts.id", "memo_evaluation_attempts.source_run_id"],
        ),
        # PostgreSQL generated this name for the migration's unnamed constraint.
        CheckConstraint(
            "status in ('started','failed','accepted')",
            name="memo_evaluation_attempts_status_check",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    source_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("gold_research_memo_runs.id"), index=True
    )
    baseline_id: Mapped[UUID | None]
    retry_of: Mapped[UUID | None]
    status: Mapped[str] = mapped_column(String)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    draft_digest: Mapped[str | None] = mapped_column(String(64))
    configuration: Mapped[dict] = mapped_column(JSONB)
    artifacts: Mapped[dict] = mapped_column(JSONB)
    aliases: Mapped[dict] = mapped_column(JSONB)
    citations: Mapped[list] = mapped_column(JSONB)
    result: Mapped[dict] = mapped_column(JSONB)
    gateway: Mapped[dict] = mapped_column(JSONB)


class MemoEvaluationReview(Base):
    """An independently attributable review bound to the reviewed output digest."""

    __tablename__ = "memo_evaluation_reviews"
    __table_args__ = (
        ForeignKeyConstraint(
            ["attempt_id", "draft_digest"],
            ["memo_evaluation_attempts.id", "memo_evaluation_attempts.draft_digest"],
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    attempt_id: Mapped[UUID] = mapped_column(index=True)
    draft_digest: Mapped[str] = mapped_column(String(64))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    review: Mapped[dict] = mapped_column(JSONB)
