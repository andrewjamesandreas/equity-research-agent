"""Retain unchanged Stock Peers evidence selected for each ResearchJob.

Revision ID: b3d5f7a9c1e4
Revises: f4e6a21b9c03
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b3d5f7a9c1e4"
down_revision = "f4e6a21b9c03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add peer evidence without fabricating peer memberships for historical jobs."""
    op.create_table(
        "bronze_peer_sets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "research_job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("research_job.id"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("dataset", sa.String(), nullable=False),
        sa.Column("subject_symbol", sa.String(10), nullable=False),
        sa.Column("request_params", postgresql.JSONB(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_data", postgresql.JSONB(), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("research_job_id", name="uq_bronze_peer_set_research_job"),
    )
    op.create_index(
        "ix_bronze_peer_sets_subject_symbol", "bronze_peer_sets", ["subject_symbol"]
    )


def downgrade() -> None:
    """Remove this evidence table without changing legacy financial evidence."""
    op.drop_table("bronze_peer_sets")
