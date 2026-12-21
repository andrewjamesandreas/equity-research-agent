"""Allow quote-only memo facts without inventing a trading currency.

Revision ID: a2c4e6f8b0d2
Revises: e6a8c0e2f4b6
"""

from alembic import op
import sqlalchemy as sa

revision = "a2c4e6f8b0d2"
down_revision = "e6a8c0e2f4b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve legacy rows while allowing absent provider quote currency."""
    op.alter_column(
        "silver_market_data", "currency", existing_type=sa.String(), nullable=True
    )


def downgrade() -> None:
    """Restore the constraint only after unknown-currency facts are resolved.

    PostgreSQL rejects this change if NULL records exist rather than inventing
    currency or deleting retained evidence.
    """
    op.alter_column(
        "silver_market_data", "currency", existing_type=sa.String(), nullable=False
    )
