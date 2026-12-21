"""Save frozen span input and local-to-canonical passage mapping.

Revision ID: 2d4f6a8c0e12
Revises: 8c2e4a6b0d19
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "2d4f6a8c0e12"
down_revision = "8c2e4a6b0d19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "gold_question_executions",
        sa.Column(
            "prepared_citation_snapshot", JSONB(none_as_null=True), nullable=True
        ),
    )
    op.add_column(
        "gold_question_executions",
        sa.Column("passage_ref_mapping", JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("gold_question_executions", "passage_ref_mapping")
    op.drop_column("gold_question_executions", "prepared_citation_snapshot")
