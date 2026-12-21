"""Default future ResearchJobs to the financial memo workflow.

Revision ID: e7f9a1b3c5d0
Revises: d6f8a0c2e4b9
"""

from alembic import op
import sqlalchemy as sa

revision = "e7f9a1b3c5d0"
down_revision = "d6f8a0c2e4b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Change only the default, preserving every saved workflow identity."""
    op.alter_column(
        "research_job",
        "workflow_version",
        existing_type=sa.String(40),
        existing_nullable=False,
        server_default="financial_memo/v1",
    )


def downgrade() -> None:
    """Restore the previous insert default without rewriting existing jobs."""
    op.alter_column(
        "research_job",
        "workflow_version",
        existing_type=sa.String(40),
        existing_nullable=False,
        server_default="legacy_graph/v1",
    )
