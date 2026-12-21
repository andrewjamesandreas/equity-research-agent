"""Research memo models: selected memo runs, their attempts, and interruptions."""

from datetime import datetime
from typing import Any
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class ResearchMemoInterruption(Base):
    """Saved publications and current recovery delivery for an interrupted memo."""

    __tablename__ = "gold_research_memo_interruptions"
    __table_args__ = (
        CheckConstraint(
            "dispatch_expires_at IS NULL OR dispatch_token IS NOT NULL",
            name="ck_memo_interruption_dispatch",
        ),
        CheckConstraint(
            "(financial_analysis_set_id IS NULL) <> (financial_unavailability_job_id IS NULL)",
            name="ck_memo_interruption_financial_outcome",
        ),
        CheckConstraint(
            "financial_unavailability_job_id IS NULL OR financial_unavailability_job_id = research_job_id",
            name="ck_memo_interruption_unavailability_ownership",
        ),
    )

    research_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("research_job.id", ondelete="CASCADE"), primary_key=True
    )
    assessment_set_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_assessment_sets.id", ondelete="CASCADE")
    )
    financial_analysis_set_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("gold_financial_analysis_sets.id", ondelete="CASCADE")
    )
    financial_unavailability_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "financial_unavailability.research_job_id",
            name="fk_memo_interruption_financial_unavailability",
        )
    )
    reason: Mapped[str] = mapped_column(String(40))
    dispatch_token: Mapped[uuid.UUID | None] = mapped_column()
    dispatch_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class ResearchMemoRun(Base):
    """One selected memo identity with immutable original inputs and terminal content."""

    __tablename__ = "gold_research_memo_runs"
    __table_args__ = (
        CheckConstraint("length(input_digest) = 64", name="ck_memo_input_digest"),
        CheckConstraint(
            "configuration_digest = configuration_snapshot->>'content_digest'",
            name="ck_memo_configuration_digest",
        ),
        CheckConstraint(
            "jsonb_typeof(cited_passages) = 'array'",
            name="ck_memo_citation_array",
        ),
        CheckConstraint(
            "(status = 'pending' AND output_snapshot IS NULL AND failure_snapshot IS NULL AND completed_at IS NULL AND cited_passages = '[]'::jsonb) OR "
            "(status = 'completed' AND output_snapshot IS NOT NULL AND failure_snapshot IS NULL AND completed_at IS NOT NULL) OR "
            "(status = 'failed' AND output_snapshot IS NULL AND failure_snapshot IS NOT NULL AND completed_at IS NOT NULL AND cited_passages = '[]'::jsonb)",
            name="ck_memo_terminal_shape",
        ),
        CheckConstraint(
            "jsonb_typeof(cited_financial_evidence) = 'array' AND (status = 'completed' OR cited_financial_evidence = '[]'::jsonb)",
            name="ck_memo_financial_citations",
        ),
        CheckConstraint("completed_at >= created_at", name="ck_memo_timestamps"),
        CheckConstraint(
            "(claim_token IS NULL) = (claim_expires_at IS NULL)",
            name="ck_memo_claim_pair",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    research_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("research_job.id", ondelete="CASCADE"), unique=True
    )
    assessment_set_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_assessment_sets.id", ondelete="RESTRICT")
    )
    financial_analysis_set_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "gold_financial_analysis_sets.id",
            ondelete="RESTRICT",
            name="fk_memo_financial_analysis_set",
        )
    )
    cited_financial_evidence: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    input_digest: Mapped[str] = mapped_column(String(64))
    input_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    configuration_digest: Mapped[str] = mapped_column(String(64))
    configuration_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending"
    )
    output_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    cited_passages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    failure_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    claim_token: Mapped[uuid.UUID | None] = mapped_column()
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ResearchMemoAttempt(Base):
    """Ordered memo invocations retain diagnostics across recovery."""

    __tablename__ = "gold_research_memo_attempts"
    __table_args__ = (
        UniqueConstraint("run_id", "attempt_number"),
        CheckConstraint("attempt_number > 0", name="ck_memo_attempt_number"),
        CheckConstraint(
            "(token IS NULL) = (expires_at IS NULL)", name="ck_memo_attempt_claim_pair"
        ),
        CheckConstraint(
            "(status = 'running' AND token IS NOT NULL AND completed_at IS NULL AND failure_snapshot IS NULL) OR "
            "(status = 'expired' AND token IS NOT NULL AND completed_at IS NOT NULL AND failure_snapshot IS NULL) OR "
            "(status = 'completed' AND token IS NOT NULL AND completed_at IS NOT NULL AND failure_snapshot IS NULL) OR "
            "(status = 'failed' AND completed_at IS NOT NULL AND failure_snapshot IS NOT NULL)",
            name="ck_memo_attempt_shape",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_research_memo_runs.id", ondelete="CASCADE")
    )
    attempt_number: Mapped[int] = mapped_column()
    token: Mapped[uuid.UUID | None] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )

    execution_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
