"""Publish immutable complete Question Assessment sets.

Revision ID: c9e1f3a5b7d0
Revises: b8d0f2a4c6e9
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c9e1f3a5b7d0"
down_revision = "b8d0f2a4c6e9"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_SET_FUNCTION = """
CREATE FUNCTION guard_complete_assessment_set() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    batch record;
    expected jsonb;
    question_count integer;
BEGIN
    IF TG_OP = 'DELETE' AND NOT EXISTS (
        SELECT 1 FROM gold_question_assessment_batches WHERE id = OLD.batch_id
    ) THEN
        RETURN OLD;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Complete assessment sets are immutable' USING ERRCODE = '23514';
    END IF;
    SELECT * INTO batch FROM gold_question_assessment_batches WHERE id = NEW.batch_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Assessment set batch is missing' USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM research_job WHERE id = batch.research_job_id
        AND status IN ('pending', 'running')
    ) THEN
        RAISE EXCEPTION 'Assessment set requires an active ResearchJob' USING ERRCODE = '23514';
    END IF;
    question_count := jsonb_array_length(batch.question_set_snapshot->'questions');
    SELECT jsonb_agg(to_jsonb(assessment.id::text) ORDER BY question.position)
    INTO expected
    FROM jsonb_array_elements(batch.question_set_snapshot->'questions')
        WITH ORDINALITY AS question(snapshot, position)
    JOIN gold_question_assessments AS assessment
        ON assessment.batch_id = batch.id
        AND assessment.question_id = question.snapshot->>'question_id'
    JOIN gold_question_executions AS execution
        ON execution.id = assessment.execution_id
        AND execution.batch_id = batch.id
        AND execution.question_id = assessment.question_id
        AND execution.status = 'completed';
    IF jsonb_array_length(COALESCE(expected, '[]'::jsonb)) <> question_count
        OR (SELECT count(*) FROM gold_question_executions WHERE batch_id = batch.id) <> question_count
        OR (SELECT count(*) FROM gold_question_assessments WHERE batch_id = batch.id) <> question_count
        OR NEW.assessment_ids IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'Assessment set is incomplete or out of order' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

CREATE_SET_TRIGGER = """
CREATE TRIGGER complete_assessment_set_guard
BEFORE INSERT OR UPDATE OR DELETE ON gold_question_assessment_sets
FOR EACH ROW EXECUTE FUNCTION guard_complete_assessment_set()
"""

DROP_SET_FUNCTION = "DROP FUNCTION guard_complete_assessment_set()"


def upgrade() -> None:
    """Add one guarded, ordered readiness publication per batch."""
    op.create_table(
        "gold_question_assessment_sets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("batch_id", sa.UUID(), nullable=False),
        sa.Column("assessment_ids", postgresql.JSONB(), nullable=False),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("batch_id"),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["gold_question_assessment_batches.id"], ondelete="CASCADE"
        ),
    )
    op.execute(CREATE_SET_FUNCTION)
    op.execute(CREATE_SET_TRIGGER)


def downgrade() -> None:
    """Remove set publication while retaining question assessments."""
    op.drop_table("gold_question_assessment_sets")
    op.execute(DROP_SET_FUNCTION)
