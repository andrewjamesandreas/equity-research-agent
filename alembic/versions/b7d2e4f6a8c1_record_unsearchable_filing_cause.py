"""Record why a processing job's unsearchable filing failed.

Revision ID: b7d2e4f6a8c1
Revises: 6a47e27c844f
"""

from alembic import op
import sqlalchemy as sa

revision = "b7d2e4f6a8c1"
down_revision = "6a47e27c844f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Leave existing failures without a cause, which reads as a preparation failure."""
    op.add_column(
        "sec_filing_processing_jobs",
        sa.Column("unsearchable_cause", sa.String(40), nullable=True),
    )
    op.create_check_constraint(
        "ck_sec_processing_job_unsearchable_cause",
        "sec_filing_processing_jobs",
        "unsearchable_cause IN ('sec_unavailable')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_sec_processing_job_unsearchable_cause",
        "sec_filing_processing_jobs",
        type_="check",
    )
    op.drop_column("sec_filing_processing_jobs", "unsearchable_cause")
