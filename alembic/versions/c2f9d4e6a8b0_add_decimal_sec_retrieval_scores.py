"""Add readable decimal values to persisted SEC retrieval scores.

Revision ID: c2f9d4e6a8b0
Revises: 9d6f3a2b1c40
"""

from fractions import Fraction
from typing import Any

from alembic import op
import sqlalchemy as sa


revision = "c2f9d4e6a8b0"
down_revision = "9d6f3a2b1c40"
branch_labels = None
depends_on = None


def _add_decimal(value: Any) -> Any:
    if isinstance(value, list):
        return [_add_decimal(item) for item in value]
    if isinstance(value, dict):
        converted = {key: _add_decimal(item) for key, item in value.items()}
        if "numerator" in converted and "denominator" in converted:
            converted.pop("percent", None)
            converted["decimal"] = float(
                Fraction(converted["numerator"], converted["denominator"])
            )
        return converted
    return value


def upgrade() -> None:
    connection = op.get_bind()
    for table_name, column_name in (
        ("sec_retrieval_evaluation_runs", "aggregate_metrics"),
        ("sec_retrieval_question_results", "metrics"),
    ):
        table = sa.table(
            table_name,
            sa.column("id", sa.Uuid()),
            sa.column(column_name, sa.JSON()),
        )
        rows = connection.execute(
            sa.select(table.c.id, table.c[column_name]).where(
                table.c[column_name].is_not(None)
            )
        ).all()
        for row_id, metrics in rows:
            connection.execute(
                sa.update(table)
                .where(table.c.id == row_id)
                .values({column_name: _add_decimal(metrics)})
            )


def downgrade() -> None:
    raise NotImplementedError(
        "Persisted SEC retrieval score enrichment is not reversible."
    )
