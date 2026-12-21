"""Retain financial units, duration and original Provider Payload provenance.

Revision ID: f4e6a21b9c03
Revises: f5c7e9a1b3d6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4e6a21b9c03"
down_revision = "f5c7e9a1b3d6"
branch_labels = None
depends_on = None

_FINANCIAL_TABLES = (
    "silver_income_statements",
    "silver_balance_sheets",
    "silver_cash_flow_statements",
    "silver_key_metrics",
)


def upgrade() -> None:
    """Preserve rows without fabricating metadata for historical evidence."""
    op.add_column(
        "bronze_provider_payloads",
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bronze_provider_payloads",
        sa.Column("source_provider_payload_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_bronze_payload_original_source",
        "bronze_provider_payloads",
        "bronze_provider_payloads",
        ["source_provider_payload_id"],
        ["id"],
    )
    for table in _FINANCIAL_TABLES:
        for name in ("currency", "period_basis"):
            op.add_column(table, sa.Column(name, sa.String(), nullable=True))
        for name in ("duration_start", "duration_end", "source_observed_at"):
            op.add_column(
                table, sa.Column(name, sa.DateTime(timezone=True), nullable=True)
            )
        op.add_column(
            table, sa.Column("metric_units", postgresql.JSONB(), nullable=True)
        )


def downgrade() -> None:
    """Remove added metadata without altering retained source values."""
    for table in _FINANCIAL_TABLES:
        for name in (
            "metric_units",
            "source_observed_at",
            "duration_end",
            "duration_start",
            "period_basis",
            "currency",
        ):
            op.drop_column(table, name)
    op.drop_constraint(
        "fk_bronze_payload_original_source",
        "bronze_provider_payloads",
        type_="foreignkey",
    )
    op.drop_column("bronze_provider_payloads", "source_provider_payload_id")
    op.drop_column("bronze_provider_payloads", "observed_at")
