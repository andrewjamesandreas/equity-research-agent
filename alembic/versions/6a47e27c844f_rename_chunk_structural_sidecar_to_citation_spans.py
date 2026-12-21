"""Rename each SEC chunk's saved structural sidecar column to citation_spans.

The saved JSON and its filing-structure version stay unchanged; only the column
name now says what it holds.

Revision ID: 6a47e27c844f
Revises: f6cf1886bc44
"""

from alembic import op


revision = "6a47e27c844f"
down_revision = "f6cf1886bc44"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Rename the column in place; saved values are kept as they are."""
    op.alter_column(
        "regulatory_filing_chunks",
        "structural_sidecar",
        new_column_name="citation_spans",
    )


def downgrade() -> None:
    """Restore the previous column name; saved values are kept as they are."""
    op.alter_column(
        "regulatory_filing_chunks",
        "citation_spans",
        new_column_name="structural_sidecar",
    )
