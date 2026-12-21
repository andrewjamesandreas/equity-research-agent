"""Retain subject and peer TTM acquisition evidence without invented fiscal dates.

Revision ID: e6a8c0e2f4b6
Revises: b3d5f7a9c1e4
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e6a8c0e2f4b6"
down_revision = "b3d5f7a9c1e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add append-only outcomes; existing evidence and jobs remain unchanged."""
    op.create_table(
        "bronze_ttm_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "research_job_id",
            sa.UUID(),
            sa.ForeignKey("research_job.id"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("dataset", sa.String(), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("request_params", postgresql.JSONB(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("raw_data", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("failure_kind", sa.String(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=True),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('success', 'unavailable', 'request_failed')",
            name="ck_ttm_snapshot_status",
        ),
        sa.CheckConstraint(
            "((status IN ('success', 'unavailable') AND failure_kind IS NULL "
            "AND retryable IS NULL AND http_status = 200 AND observed_at IS NOT NULL "
            "AND raw_data IS NOT NULL) OR "
            "(status = 'request_failed' AND retryable IS NOT NULL AND "
            "((failure_kind = 'http' AND http_status BETWEEN 400 AND 599 "
            "AND observed_at IS NOT NULL) OR "
            "(failure_kind = 'transport' AND http_status IS NULL "
            "AND observed_at IS NULL AND raw_data IS NULL)))) IS TRUE",
            name="ck_ttm_snapshot_outcome",
        ),
        sa.CheckConstraint(
            "status != 'unavailable' OR raw_data = '[]'::jsonb",
            name="ck_ttm_snapshot_unavailable",
        ),
        sa.CheckConstraint(
            "status != 'success' OR "
            "(jsonb_typeof(raw_data) = 'array' AND raw_data != '[]'::jsonb)",
            name="ck_ttm_snapshot_success",
        ),
        sa.CheckConstraint(
            "observed_at IS NULL OR observed_at >= requested_at",
            name="ck_ttm_snapshot_observation",
        ),
    )
    op.create_index(
        "ix_bronze_ttm_snapshots_research_job_id",
        "bronze_ttm_snapshots",
        ["research_job_id"],
    )
    op.create_index(
        "ix_bronze_ttm_snapshots_symbol", "bronze_ttm_snapshots", ["symbol"]
    )


def downgrade() -> None:
    """Remove this release's TTM records without altering earlier tables."""
    op.drop_table("bronze_ttm_snapshots")
