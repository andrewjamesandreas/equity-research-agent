"""Retain memo-owned execution timing and known usage without inventing history.

Revision ID: e4b6d8f0a2c5
Revises: e1a3c5f7b9d2
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e4b6d8f0a2c5"
down_revision = "e1a3c5f7b9d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Leave historical usage unknown while retaining all existing diagnostics."""
    op.add_column(
        "gold_research_memo_attempts",
        sa.Column("execution_snapshot", postgresql.JSONB(none_as_null=True)),
    )


def downgrade() -> None:
    """Refuse to discard known execution diagnostics."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM gold_research_memo_attempts WHERE execution_snapshot IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot discard retained memo execution diagnostics';
            END IF;
        END $$
    """)
    op.drop_column("gold_research_memo_attempts", "execution_snapshot")
