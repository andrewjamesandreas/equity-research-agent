"""Link each ResearchJob to its owned SEC job and freeze filing availability."""

from alembic import op
import sqlalchemy as sa

revision = "0a9b8c7d6e5f"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "research_job",
        sa.Column("sec_filing_processing_job_id", sa.UUID(), nullable=True),
    )
    op.add_column(
        "research_job",
        sa.Column("graph_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_sec_filing_processing_jobs_research_job_id",
        "sec_filing_processing_jobs",
        ["research_job_id"],
    )
    op.create_unique_constraint(
        "uq_sec_filing_processing_jobs_research_job_id_id",
        "sec_filing_processing_jobs",
        ["research_job_id", "id"],
    )
    op.create_unique_constraint(
        "uq_research_job_sec_processing_job",
        "research_job",
        ["sec_filing_processing_job_id"],
    )
    op.create_foreign_key(
        "fk_research_job_own_sec_processing_job",
        "research_job",
        "sec_filing_processing_jobs",
        ["id", "sec_filing_processing_job_id"],
        ["research_job_id", "id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_research_job_own_sec_processing_job", "research_job", type_="foreignkey"
    )
    op.drop_constraint(
        "uq_research_job_sec_processing_job", "research_job", type_="unique"
    )
    op.drop_constraint(
        "uq_sec_filing_processing_jobs_research_job_id_id",
        "sec_filing_processing_jobs",
        type_="unique",
    )
    op.drop_constraint(
        "uq_sec_filing_processing_jobs_research_job_id",
        "sec_filing_processing_jobs",
        type_="unique",
    )
    op.drop_column("research_job", "sec_filing_processing_job_id")
    op.drop_column("research_job", "graph_started_at")
