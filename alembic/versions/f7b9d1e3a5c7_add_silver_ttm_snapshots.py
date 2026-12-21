"""Persist versioned, owned TTM interpretations without fiscal-date requirements.

Revision ID: f7b9d1e3a5c7
Revises: a2c4e6f8b0d2
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f7b9d1e3a5c7"
down_revision = "a2c4e6f8b0d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_bronze_ttm_snapshot_job", "bronze_ttm_snapshots", ["id", "research_job_id"]
    )
    op.create_table(
        "silver_ttm_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "research_job_id",
            sa.UUID(),
            sa.ForeignKey("research_job.id"),
            nullable=False,
        ),
        sa.Column("bronze_snapshot_id", sa.Integer(), nullable=False),
        sa.Column("catalog_version", sa.String(), nullable=False),
        sa.Column("source_row_index", sa.Integer(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["bronze_snapshot_id", "research_job_id"],
            ["bronze_ttm_snapshots.id", "bronze_ttm_snapshots.research_job_id"],
            name="fk_silver_ttm_owned_bronze",
        ),
        sa.UniqueConstraint(
            "bronze_snapshot_id",
            "catalog_version",
            "source_row_index",
            name="uq_silver_ttm_interpretation",
        ),
    )
    op.create_index(
        "ix_silver_ttm_snapshots_research_job_id",
        "silver_ttm_snapshots",
        ["research_job_id"],
    )


def downgrade() -> None:
    op.drop_table("silver_ttm_snapshots")
    op.drop_constraint(
        "uq_bronze_ttm_snapshot_job", "bronze_ttm_snapshots", type_="unique"
    )
