"""Persist pinned assessment batches and deterministic question completions.

Revision ID: e5a7c9d1f3b6
Revises: d4f6a8b0c2e5
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e5a7c9d1f3b6"
down_revision = "d4f6a8b0c2e5"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_ASSESSMENT_TRIGGER = """
CREATE TRIGGER question_assessment_immutable
BEFORE UPDATE ON gold_question_assessments
FOR EACH ROW EXECUTE FUNCTION reject_question_assessment_update()
"""

CREATE_BATCH_TRIGGER = """
CREATE TRIGGER question_assessment_batch_immutable
BEFORE UPDATE ON gold_question_assessment_batches
FOR EACH ROW EXECUTE FUNCTION reject_question_assessment_update()
"""

CREATE_EXECUTION_TRIGGER = """
CREATE TRIGGER question_execution_completed_immutable
BEFORE UPDATE ON gold_question_executions
FOR EACH ROW WHEN (OLD.status = 'completed')
EXECUTE FUNCTION reject_question_assessment_update()
"""

CREATE_IMMUTABLE_FUNCTION = """
CREATE FUNCTION reject_question_assessment_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Question assessment records are immutable' USING ERRCODE = '23514';
END;
$$
"""

DROP_IMMUTABLE_FUNCTION = "DROP FUNCTION reject_question_assessment_update()"


def upgrade() -> None:
    """Add storage and guards without changing any historical record."""
    op.create_unique_constraint(
        "uq_sec_packet_assessment_identity",
        "sec_evidence_packets",
        ["id", "research_job_id", "content_digest"],
    )
    op.create_table(
        "gold_question_assessment_batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "research_job_id",
            sa.Uuid(),
            sa.ForeignKey("research_job.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("packet_id", sa.Uuid(), nullable=False),
        sa.Column("question_set_digest", sa.String(64), nullable=False),
        sa.Column("question_set_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("configuration_digest", sa.String(64), nullable=False),
        sa.Column("configuration_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("run_context", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "research_job_id", "packet_id", name="uq_assessment_batch_job_packet"
        ),
        sa.ForeignKeyConstraint(
            ["packet_id", "research_job_id", "question_set_digest"],
            [
                "sec_evidence_packets.id",
                "sec_evidence_packets.research_job_id",
                "sec_evidence_packets.content_digest",
            ],
            name="fk_assessment_batch_owned_packet",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "question_set_digest = question_set_snapshot->>'content_digest'",
            name="ck_assessment_batch_question_digest",
        ),
        sa.CheckConstraint(
            "configuration_digest = configuration_snapshot->>'content_digest'",
            name="ck_assessment_batch_configuration_digest",
        ),
    )
    op.create_table(
        "gold_question_executions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "batch_id",
            sa.Uuid(),
            sa.ForeignKey("gold_question_assessment_batches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("question_id", sa.String(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("run_context", postgresql.JSONB(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("model_messages", postgresql.JSONB(none_as_null=True)),
        sa.Column("model_usage", postgresql.JSONB(none_as_null=True)),
        sa.Column("provider_latency_ms", sa.Float()),
        sa.UniqueConstraint(
            "batch_id", "question_id", name="uq_question_execution_batch_question"
        ),
        sa.UniqueConstraint(
            "id",
            "batch_id",
            "question_id",
            "status",
            name="uq_question_execution_identity",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="ck_question_execution_status",
        ),
        sa.CheckConstraint(
            "input_digest = input_snapshot->>'content_digest'",
            name="ck_question_execution_input_digest",
        ),
        sa.CheckConstraint(
            "status <> 'completed' OR (completed_at IS NOT NULL AND started_at IS NOT NULL)",
            name="ck_question_execution_completed",
        ),
        sa.CheckConstraint(
            "origin <> 'deterministic_empty_evidence' OR (model_messages IS NULL AND model_usage IS NULL AND provider_latency_ms IS NULL)",
            name="ck_question_execution_deterministic_audit",
        ),
    )
    op.create_table(
        "gold_question_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("question_id", sa.String(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column(
            "execution_status", sa.String(), nullable=False, server_default="completed"
        ),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("output_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "batch_id", "question_id", name="uq_question_assessment_batch_question"
        ),
        sa.ForeignKeyConstraint(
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
        sa.CheckConstraint(
            "status = output_snapshot->>'status'", name="ck_question_assessment_status"
        ),
        sa.CheckConstraint(
            "execution_status = 'completed'",
            name="ck_question_assessment_completed_execution",
        ),
    )
    for statement in (
        CREATE_IMMUTABLE_FUNCTION,
        CREATE_BATCH_TRIGGER,
        CREATE_EXECUTION_TRIGGER,
        CREATE_ASSESSMENT_TRIGGER,
    ):
        op.execute(statement)


def downgrade() -> None:
    """Remove only the additive assessment schema and its guards."""
    op.drop_table("gold_question_assessments")
    op.drop_table("gold_question_executions")
    op.drop_table("gold_question_assessment_batches")
    op.execute(DROP_IMMUTABLE_FUNCTION)
    op.drop_constraint(
        "uq_sec_packet_assessment_identity", "sec_evidence_packets", type_="unique"
    )
