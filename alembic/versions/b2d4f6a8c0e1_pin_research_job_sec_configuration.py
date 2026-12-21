"""Pin immutable SEC retrieval configurations on ResearchJobs.

Revision ID: b2d4f6a8c0e1
Revises: a1c3e5f7b9d0
"""

from alembic import op
import sqlalchemy as sa


revision = "b2d4f6a8c0e1"
down_revision = "a1c3e5f7b9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL preserves historical jobs without inventing champion provenance.
    op.add_column(
        "research_job",
        sa.Column("sec_retrieval_configuration_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_research_job_sec_retrieval_configuration",
        "research_job",
        "sec_retrieval_configurations",
        ["sec_retrieval_configuration_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.execute("""
        CREATE FUNCTION reject_research_job_configuration_update() RETURNS trigger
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


def downgrade() -> None:
    op.execute("DROP TRIGGER research_job_configuration_immutable ON research_job")
    op.execute("DROP FUNCTION reject_research_job_configuration_update()")
    op.drop_constraint(
        "fk_research_job_sec_retrieval_configuration",
        "research_job",
        type_="foreignkey",
    )
    op.drop_column("research_job", "sec_retrieval_configuration_id")
