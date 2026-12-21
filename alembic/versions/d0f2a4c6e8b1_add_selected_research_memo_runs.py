"""Retain one selected research memo run and output per ResearchJob.

Revision ID: d0f2a4c6e8b1
Revises: f8b0d2e4a6c9
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d0f2a4c6e8b1"
down_revision = "f8b0d2e4a6c9"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_MEMO_FUNCTION = """
CREATE FUNCTION guard_research_memo_run() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    job record;
    batch record;
    publication record;
    citation jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (SELECT 1 FROM research_job WHERE id = OLD.research_job_id) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Selected memo runs cannot be deleted' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'completed' THEN
            RAISE EXCEPTION 'Completed memo output is immutable' USING ERRCODE = '23514';
        END IF;
        IF (NEW.id, NEW.research_job_id, NEW.assessment_set_id, NEW.input_digest,
            NEW.input_snapshot, NEW.configuration_digest, NEW.configuration_snapshot, NEW.created_at)
            IS DISTINCT FROM
            (OLD.id, OLD.research_job_id, OLD.assessment_set_id, OLD.input_digest,
            OLD.input_snapshot, OLD.configuration_digest, OLD.configuration_snapshot, OLD.created_at) THEN
            RAISE EXCEPTION 'Memo identity and original pins are immutable' USING ERRCODE = '23514';
        END IF;
    END IF;
    SELECT * INTO job FROM research_job WHERE id = NEW.research_job_id;
    SELECT * INTO publication FROM gold_question_assessment_sets WHERE id = NEW.assessment_set_id;
    SELECT * INTO batch FROM gold_question_assessment_batches WHERE id = publication.batch_id;
    IF job.id IS NULL OR batch.research_job_id IS DISTINCT FROM job.id
        OR (NEW.input_snapshot->>'assessment_set_id') IS DISTINCT FROM publication.id::text
        OR (NEW.input_snapshot->'context'->>'research_job_id') IS DISTINCT FROM job.id::text
        OR (NEW.input_snapshot->'context'->>'owner_user_id') IS DISTINCT FROM job.user_id::text
        OR (NEW.input_snapshot->'context'->>'assessment_batch_id') IS DISTINCT FROM batch.id::text THEN
        RAISE EXCEPTION 'Memo requires its owned published assessment set' USING ERRCODE = '23514';
    END IF;
    IF job.status NOT IN ('pending', 'running') THEN
        RAISE EXCEPTION 'Memo writes require an active ResearchJob' USING ERRCODE = '23514';
    END IF;
    FOR citation IN SELECT value FROM jsonb_array_elements(NEW.cited_passages) LOOP
        IF NOT EXISTS (
            SELECT 1 FROM gold_question_cited_passages AS passage
            WHERE passage.id::text = citation->>'passage_id'
            AND publication.assessment_ids @> jsonb_build_array(passage.assessment_id::text)
            AND passage.snapshot = citation
        ) THEN
            RAISE EXCEPTION 'Memo cited passage must match its owned authoritative source' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$
"""

CREATE_MEMO_TRIGGER = """
CREATE TRIGGER research_memo_run_guard
BEFORE INSERT OR UPDATE OR DELETE ON gold_research_memo_runs
FOR EACH ROW EXECUTE FUNCTION guard_research_memo_run()
"""

DROP_MEMO_FUNCTION = "DROP FUNCTION guard_research_memo_run()"


def upgrade() -> None:
    """Add guarded memo storage without backfilling or changing historic jobs."""
    op.create_table(
        "gold_research_memo_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("assessment_set_id", sa.UUID(), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("configuration_digest", sa.String(64), nullable=False),
        sa.Column("configuration_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(20), server_default="pending", nullable=False),
        sa.Column(
            "output_snapshot", postgresql.JSONB(none_as_null=True), nullable=True
        ),
        sa.Column(
            "cited_passages",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "failure_snapshot", postgresql.JSONB(none_as_null=True), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("research_job_id"),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["research_job.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["assessment_set_id"],
            ["gold_question_assessment_sets.id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("length(input_digest) = 64", name="ck_memo_input_digest"),
        sa.CheckConstraint(
            "configuration_digest = configuration_snapshot->>'content_digest'",
            name="ck_memo_configuration_digest",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(cited_passages) = 'array'", name="ck_memo_citation_array"
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND output_snapshot IS NULL AND failure_snapshot IS NULL AND completed_at IS NULL AND cited_passages = '[]'::jsonb) OR "
            "(status = 'completed' AND output_snapshot IS NOT NULL AND failure_snapshot IS NULL AND completed_at IS NOT NULL) OR "
            "(status = 'failed' AND output_snapshot IS NULL AND failure_snapshot IS NOT NULL AND completed_at IS NOT NULL AND cited_passages = '[]'::jsonb)",
            name="ck_memo_terminal_shape",
        ),
        sa.CheckConstraint("completed_at >= created_at", name="ck_memo_timestamps"),
    )
    op.execute(CREATE_MEMO_FUNCTION)
    op.execute(CREATE_MEMO_TRIGGER)


def downgrade() -> None:
    """Remove memo output storage while preserving jobs and saved assessments."""
    op.drop_table("gold_research_memo_runs")
    op.execute(DROP_MEMO_FUNCTION)
