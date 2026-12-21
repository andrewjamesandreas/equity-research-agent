"""Publish immutable, owned Financial Analysis Sets.

Revision ID: c5e7f9a1b3d8
Revises: b4e6f8a0c2d9
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c5e7f9a1b3d8"
down_revision = "b4e6f8a0c2d9"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_FUNCTION = """
CREATE FUNCTION guard_financial_analysis_set() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Financial Analysis Sets are immutable' USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM research_job WHERE id = NEW.research_job_id
        AND status IN ('pending', 'running')) THEN
        RAISE EXCEPTION 'Financial Analysis Set requires an active ResearchJob' USING ERRCODE = '23514';
    END IF;
    IF NEW.snapshot->>'schema_version' IS DISTINCT FROM 'financial_analysis/v1'
        OR NEW.snapshot->'sources'->'selections'->>'research_job_id' IS DISTINCT FROM NEW.research_job_id::text
        OR NOT EXISTS (SELECT 1 FROM financial_acquisitions WHERE research_job_id = NEW.research_job_id
            AND id::text = NEW.snapshot->'sources'->'selections'->>'id') THEN
        RAISE EXCEPTION 'Financial Analysis Set source ownership differs' USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM financial_payload_selections
        WHERE research_job_id = NEW.research_job_id AND category = 'statement_history')
        OR NOT EXISTS (SELECT 1 FROM financial_payload_selections
        WHERE research_job_id = NEW.research_job_id AND category = 'quote')
        OR NOT EXISTS (SELECT 1 FROM financial_acquisitions
        WHERE research_job_id = NEW.research_job_id AND (peer_set_id IS NOT NULL OR peer_set_failure IS NOT NULL))
        OR NOT EXISTS (SELECT 1 FROM financial_ttm_selections WHERE research_job_id = NEW.research_job_id)
        OR EXISTS (SELECT 1 FROM financial_ttm_selections WHERE research_job_id = NEW.research_job_id AND bronze_snapshot_id IS NULL) THEN
        RAISE EXCEPTION 'Financial Analysis Set requires complete selected outcomes' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

CREATE_TRIGGER = """
CREATE TRIGGER financial_analysis_set_guard BEFORE INSERT OR UPDATE OR DELETE
ON gold_financial_analysis_sets FOR EACH ROW EXECUTE FUNCTION guard_financial_analysis_set()
"""

CREATE_SELECTION_FUNCTION = """
CREATE FUNCTION guard_published_financial_ttm_request() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM gold_financial_analysis_sets WHERE research_job_id = NEW.research_job_id) THEN
        RAISE EXCEPTION 'Published financial TTM membership is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

CREATE_SELECTION_TRIGGER = """
CREATE TRIGGER published_financial_ttm_request_guard BEFORE INSERT ON financial_ttm_selections
FOR EACH ROW EXECUTE FUNCTION guard_published_financial_ttm_request()
"""

DROP_FUNCTION = "DROP FUNCTION guard_financial_analysis_set()"

DROP_SELECTION_FUNCTION = "DROP FUNCTION guard_published_financial_ttm_request()"


def upgrade() -> None:
    """Add the selected publication and freeze its complete source membership."""
    op.create_table(
        "gold_financial_analysis_sets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("snapshot_digest", sa.String(64), nullable=False),
        sa.Column("references", postgresql.JSONB(), nullable=False),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("research_job_id"),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["financial_acquisitions.research_job_id"]
        ),
    )
    for statement in (
        CREATE_FUNCTION,
        CREATE_TRIGGER,
        CREATE_SELECTION_FUNCTION,
        CREATE_SELECTION_TRIGGER,
    ):
        op.execute(statement)


def downgrade() -> None:
    """Remove publications while retaining acquisition and Silver source data."""
    op.execute(
        "DROP TRIGGER published_financial_ttm_request_guard ON financial_ttm_selections"
    )
    op.execute(DROP_SELECTION_FUNCTION)
    op.drop_table("gold_financial_analysis_sets")
    op.execute(DROP_FUNCTION)
