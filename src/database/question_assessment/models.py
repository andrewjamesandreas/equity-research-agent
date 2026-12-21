"""Question assessment models: batches, executions, budgets, and cited assessments."""

from datetime import datetime
from typing import Any
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


class QuestionAssessmentBatch(Base):
    """One pipeline-selected, configuration-pinned batch per owned packet."""

    __tablename__ = "gold_question_assessment_batches"
    __table_args__ = (
        UniqueConstraint(
            "research_job_id", "packet_id", name="uq_assessment_batch_job_packet"
        ),
        ForeignKeyConstraint(
            ["packet_id", "research_job_id", "question_set_digest"],
            [
                "sec_evidence_packets.id",
                "sec_evidence_packets.research_job_id",
                "sec_evidence_packets.content_digest",
            ],
            name="fk_assessment_batch_owned_packet",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "question_set_digest = question_set_snapshot->>'content_digest'",
            name="ck_assessment_batch_question_digest",
        ),
        CheckConstraint(
            "configuration_digest = configuration_snapshot->>'content_digest'",
            name="ck_assessment_batch_configuration_digest",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    research_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("research_job.id", ondelete="CASCADE")
    )
    packet_id: Mapped[uuid.UUID] = mapped_column()
    question_set_digest: Mapped[str] = mapped_column(String(64))
    question_set_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    configuration_digest: Mapped[str] = mapped_column(String(64))
    configuration_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    run_context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class QuestionAssessmentSet(Base):
    """Immutable readiness publication retaining the batch's ordered result IDs."""

    __tablename__ = "gold_question_assessment_sets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_assessment_batches.id", ondelete="CASCADE"),
        unique=True,
    )
    assessment_ids: Mapped[list[str]] = mapped_column(JSONB)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class QuestionExecution(Base):
    """One durable question execution with retained input and application context."""

    __tablename__ = "gold_question_executions"
    __table_args__ = (
        UniqueConstraint(
            "batch_id", "question_id", name="uq_question_execution_batch_question"
        ),
        UniqueConstraint("claim_token", name="uq_question_execution_claim_token"),
        UniqueConstraint(
            "id",
            "batch_id",
            "question_id",
            "status",
            name="uq_question_execution_identity",
        ),
        UniqueConstraint("id", "batch_id", name="uq_question_execution_id_batch"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="ck_question_execution_status",
        ),
        CheckConstraint(
            "(claim_token IS NULL) = (claim_expires_at IS NULL)",
            name="ck_question_execution_claim_pair",
        ),
        CheckConstraint(
            "input_digest = input_snapshot->>'content_digest'",
            name="ck_question_execution_input_digest",
        ),
        CheckConstraint(
            "status <> 'completed' OR (completed_at IS NOT NULL AND started_at IS NOT NULL)",
            name="ck_question_execution_completed",
        ),
        CheckConstraint(
            "status <> 'failed' OR (failure_snapshot IS NOT NULL AND completed_at IS NOT NULL AND started_at IS NOT NULL AND model_messages IS NULL AND proposal_snapshot IS NULL)",
            name="ck_question_execution_failed_diagnostics",
        ),
        CheckConstraint(
            "status <> 'completed' OR failure_snapshot IS NULL",
            name="ck_question_execution_no_completed_failure",
        ),
        CheckConstraint(
            "origin <> 'deterministic_empty_evidence' OR (model_messages IS NULL AND model_usage IS NULL AND provider_latency_ms IS NULL)",
            name="ck_question_execution_deterministic_audit",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_assessment_batches.id", ondelete="CASCADE")
    )
    question_id: Mapped[str] = mapped_column(String)
    attempt_id: Mapped[uuid.UUID] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(String)
    origin: Mapped[str] = mapped_column(String)
    input_digest: Mapped[str] = mapped_column(String(64))
    input_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    run_context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    model_messages: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    model_usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    provider_latency_ms: Mapped[float | None] = mapped_column(Float)
    attempts_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    failure_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    claim_token: Mapped[uuid.UUID | None] = mapped_column()
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    proposal_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    prepared_citation_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    passage_ref_mapping: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )


class QuestionExecutionAttempt(Base):
    """Retained claim lifecycle for each attempt, including expired workers."""

    __tablename__ = "gold_question_execution_attempts"
    __table_args__ = (
        UniqueConstraint("id", "execution_id", name="uq_question_attempt_id_execution"),
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'expired')",
            name="ck_question_attempt_status",
        ),
        CheckConstraint("expires_at > started_at", name="ck_question_attempt_expiry"),
        CheckConstraint(
            "(token IS NULL) = (expires_at IS NULL)",
            name="ck_question_attempt_claim_pair",
        ),
        CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)",
            name="ck_question_attempt_finished",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_executions.id", ondelete="CASCADE"), index=True
    )
    token: Mapped[uuid.UUID | None] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(String)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_type: Mapped[str | None] = mapped_column(String(200))
    attempts_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    failure_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )


class QuestionBatchBudgetReservation(Base):
    """Durable provider-request reservation against a pinned assessment batch."""

    __tablename__ = "gold_question_batch_budget_reservations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["execution_id", "batch_id"],
            ["gold_question_executions.id", "gold_question_executions.batch_id"],
            name="fk_question_batch_budget_execution",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["question_execution_attempt_id", "execution_id"],
            [
                "gold_question_execution_attempts.id",
                "gold_question_execution_attempts.execution_id",
            ],
            name="fk_question_batch_budget_attempt",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "reserved_input_tokens >= 0",
            name="ck_question_batch_budget_reserved_input",
        ),
        CheckConstraint(
            "reserved_output_tokens > 0",
            name="ck_question_batch_budget_reserved_output",
        ),
        CheckConstraint(
            "actual_input_tokens IS NULL OR actual_input_tokens >= 0",
            name="ck_question_batch_budget_actual_input",
        ),
        CheckConstraint(
            "actual_output_tokens IS NULL OR actual_output_tokens >= 0",
            name="ck_question_batch_budget_actual_output",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(index=True)
    execution_id: Mapped[uuid.UUID] = mapped_column()
    question_execution_attempt_id: Mapped[uuid.UUID] = mapped_column()
    reserved_input_tokens: Mapped[int] = mapped_column(Integer)
    reserved_output_tokens: Mapped[int] = mapped_column(Integer)
    actual_input_tokens: Mapped[int | None] = mapped_column(Integer)
    actual_output_tokens: Mapped[int | None] = mapped_column(Integer)
    reserved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionAssessment(Base):
    """Immutable completed output, unique by batch and pinned question identity."""

    __tablename__ = "gold_question_assessments"
    __table_args__ = (
        UniqueConstraint(
            "batch_id", "question_id", name="uq_question_assessment_batch_question"
        ),
        ForeignKeyConstraint(
            ["execution_id", "batch_id", "question_id", "execution_status"],
            [
                "gold_question_executions.id",
                "gold_question_executions.batch_id",
                "gold_question_executions.question_id",
                "gold_question_executions.status",
            ],
            name="fk_question_assessment_execution",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status = output_snapshot->>'status'", name="ck_question_assessment_status"
        ),
        CheckConstraint(
            "execution_status = 'completed'",
            name="ck_question_assessment_completed_execution",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column()
    question_id: Mapped[str] = mapped_column(String)
    execution_id: Mapped[uuid.UUID] = mapped_column(unique=True)
    execution_status: Mapped[str] = mapped_column(
        String, default="completed", server_default="completed"
    )
    status: Mapped[str] = mapped_column(String)
    output_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class QuestionCitedPassage(Base):
    """One immutable citation snapshot linked to its stored chunk and document."""

    __tablename__ = "gold_question_cited_passages"
    __table_args__ = (
        UniqueConstraint(
            "assessment_id", "position", name="uq_question_passage_position"
        ),
        UniqueConstraint("id", "assessment_id", name="uq_question_passage_parent"),
        ForeignKeyConstraint(
            ["chunk_id", "chunking_operation_id"],
            [
                "regulatory_filing_chunks.chunk_id",
                "regulatory_filing_chunks.chunking_operation_id",
            ],
            name="fk_question_passage_chunk",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["chunking_operation_id", "document_id"],
            [
                "regulatory_filing_chunking_operations.id",
                "regulatory_filing_chunking_operations.filing_document_id",
            ],
            name="fk_question_passage_document",
            ondelete="RESTRICT",
        ),
        CheckConstraint("position >= 0", name="ck_question_passage_position"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    assessment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_assessments.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(Integer)
    packet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sec_evidence_packets.id", ondelete="RESTRICT")
    )
    chunk_id: Mapped[str] = mapped_column(String)
    chunking_operation_id: Mapped[uuid.UUID] = mapped_column()
    document_id: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)


class QuestionEvidenceFinding(Base):
    """One immutable identified factual statement within an assessment."""

    __tablename__ = "gold_question_evidence_findings"
    __table_args__ = (
        UniqueConstraint(
            "assessment_id", "position", name="uq_question_finding_position"
        ),
        UniqueConstraint("id", "assessment_id", name="uq_question_finding_parent"),
        CheckConstraint("position >= 0", name="ck_question_finding_position"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    assessment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gold_question_assessments.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)


class QuestionFindingPassage(Base):
    """Ordered supporting passages; both endpoints must belong to one assessment."""

    __tablename__ = "gold_question_finding_passages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["finding_id", "assessment_id"],
            [
                "gold_question_evidence_findings.id",
                "gold_question_evidence_findings.assessment_id",
            ],
            name="fk_question_support_finding",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["passage_id", "assessment_id"],
            [
                "gold_question_cited_passages.id",
                "gold_question_cited_passages.assessment_id",
            ],
            name="fk_question_support_passage",
            ondelete="CASCADE",
        ),
        UniqueConstraint("finding_id", "position", name="uq_question_support_position"),
        CheckConstraint("position >= 0", name="ck_question_support_position"),
    )

    finding_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    passage_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    assessment_id: Mapped[uuid.UUID] = mapped_column()
    position: Mapped[int] = mapped_column(Integer)
