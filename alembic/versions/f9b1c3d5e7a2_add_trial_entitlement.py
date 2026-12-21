"""Add an explicit operator-controlled trial entitlement.

Revision ID: f9b1c3d5e7a2
Revises: a9b1c3d5e7f2
"""

from alembic import op
import sqlalchemy as sa

revision = "f9b1c3d5e7a2"
down_revision = "a9b1c3d5e7f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Treat historical and new accounts as trial until explicitly trusted."""
    op.add_column(
        "user",
        sa.Column("is_trial", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("user", "is_trial")
