"""Retain category check metadata and cross-job peer/TTM source lineage.

Revision ID: b4e6f8a0c2d9
Revises: a3d5f7b9c1e6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b4e6f8a0c2d9"
down_revision = "a3d5f7b9c1e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add empty check storage and nullable source identities without backfilling checks."""
    for table, column in (
        ("bronze_peer_sets", "source_peer_set_id"),
        ("bronze_ttm_snapshots", "source_ttm_snapshot_id"),
    ):
        op.add_column(table, sa.Column(column, sa.Integer(), nullable=True))
        op.create_foreign_key(f"fk_{column}", table, table, [column], ["id"])
    op.create_table(
        "financial_acquisition_checks",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "research_job_id",
            sa.UUID(),
            sa.ForeignKey("financial_acquisitions.research_job_id"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("content_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reporting_periods", postgresql.JSONB(), nullable=False),
        sa.Column(
            "reporting_period_changed_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("latest_filing_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "source_check_id",
            sa.UUID(),
            sa.ForeignKey("financial_acquisition_checks.id"),
            nullable=True,
        ),
        sa.UniqueConstraint(
            "research_job_id", "category", "symbol", name="uq_financial_check_selection"
        ),
        sa.CheckConstraint(
            "category IN ('statement_history', 'quote', 'peer_set', 'ttm')",
            name="ck_financial_check_category",
        ),
        sa.CheckConstraint(
            "content_changed_at <= checked_at AND (reporting_period_changed_at IS NULL OR reporting_period_changed_at <= checked_at)",
            name="ck_financial_check_times",
        ),
    )
    op.create_index(
        "ix_financial_check_reuse",
        "financial_acquisition_checks",
        ["provider", "category", "symbol", "checked_at"],
    )
    op.execute(
        "CREATE TRIGGER financial_acquisition_checks_immutable BEFORE UPDATE OR DELETE ON financial_acquisition_checks FOR EACH ROW EXECUTE FUNCTION guard_financial_acquisition_selection()"
    )


def downgrade() -> None:
    """Remove checks and optional clone identities while retaining original evidence."""
    op.drop_table("financial_acquisition_checks")
    for table, column in (
        ("bronze_ttm_snapshots", "source_ttm_snapshot_id"),
        ("bronze_peer_sets", "source_peer_set_id"),
    ):
        op.drop_constraint(f"fk_{column}", table, type_="foreignkey")
        op.drop_column(table, column)
