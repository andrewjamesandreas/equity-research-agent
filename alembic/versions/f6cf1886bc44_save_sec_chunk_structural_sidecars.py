"""Save each SEC chunk's structural sidecar when the chunk is published.

Revision ID: f6cf1886bc44
Revises: 4d6f8a0c2e35
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f6cf1886bc44"
down_revision = "4d6f8a0c2e35"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add a nullable sidecar; existing chunks keep using a filing reparse."""
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column(
            "structural_sidecar",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="Versioned filing structure saved when the chunk was published",
        ),
    )


def downgrade() -> None:
    """Drop saved sidecars; span preparation reparses each filing again."""
    op.drop_column("regulatory_filing_chunks", "structural_sidecar")
