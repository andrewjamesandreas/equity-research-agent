"""Describe silver_market_data.currency as the provider's quote currency.

Revision ID: 4d6f8a0c2e35
Revises: 3c5e7a9b1d24
"""

from alembic import op
import sqlalchemy as sa

revision = "4d6f8a0c2e35"
down_revision = "3c5e7a9b1d24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Replace the initial schema's comment, which predates nullable currency."""
    op.alter_column(
        "silver_market_data",
        "currency",
        existing_type=sa.String(),
        existing_nullable=True,
        comment="Quote currency when reported by the provider",
        existing_comment="Currency of home country",
    )


def downgrade() -> None:
    """Restore the initial schema's comment."""
    op.alter_column(
        "silver_market_data",
        "currency",
        existing_type=sa.String(),
        existing_nullable=True,
        comment="Currency of home country",
        existing_comment="Quote currency when reported by the provider",
    )
