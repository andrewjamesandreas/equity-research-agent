"""Pin the execution contract without reclassifying historical research.

Revision ID: f5c7e9a1b3d6
Revises: e4b6d8f0a2c5
"""

from alembic import op
import sqlalchemy as sa


revision = "f5c7e9a1b3d6"
down_revision = "e4b6d8f0a2c5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep all prior jobs on the graph contract and retain the submission default."""
    op.add_column(
        "research_job",
        sa.Column(
            "workflow_version",
            sa.String(40),
            nullable=False,
            server_default="legacy_graph/v1",
        ),
    )
    op.create_check_constraint(
        "ck_research_job_workflow_version",
        "research_job",
        "workflow_version IN ('legacy_graph/v1', 'financial_memo/v1')",
    )
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_research_job_configuration_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.sec_retrieval_configuration_id IS DISTINCT FROM OLD.sec_retrieval_configuration_id THEN
                RAISE EXCEPTION 'ResearchJob SEC retrieval configuration is immutable'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.workflow_version IS DISTINCT FROM OLD.workflow_version THEN
                RAISE EXCEPTION 'ResearchJob workflow version is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("DROP TRIGGER research_job_configuration_immutable ON research_job")
    op.execute("""
        CREATE TRIGGER research_job_configuration_immutable
        BEFORE UPDATE OF sec_retrieval_configuration_id, workflow_version ON research_job
        FOR EACH ROW EXECUTE FUNCTION reject_research_job_configuration_update()
    """)


def downgrade() -> None:
    """Refuse to erase a financial memo job's execution identity."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM research_job WHERE workflow_version <> 'legacy_graph/v1') THEN
                RAISE EXCEPTION 'Cannot discard retained financial memo workflow versions';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER research_job_configuration_immutable ON research_job")
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_research_job_configuration_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.sec_retrieval_configuration_id IS DISTINCT FROM OLD.sec_retrieval_configuration_id THEN
                RAISE EXCEPTION 'ResearchJob SEC retrieval configuration is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER research_job_configuration_immutable
        BEFORE UPDATE OF sec_retrieval_configuration_id ON research_job
        FOR EACH ROW EXECUTE FUNCTION reject_research_job_configuration_update()
    """)
    op.drop_constraint(
        "ck_research_job_workflow_version", "research_job", type_="check"
    )
    op.drop_column("research_job", "workflow_version")
