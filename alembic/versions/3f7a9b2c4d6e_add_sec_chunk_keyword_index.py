"""Index immutable SEC chunk content for pinned English full-text search.

Revision ID: 3f7a9b2c4d6e
Revises: c2f9d4e6a8b0
"""

from alembic import op
import sqlalchemy as sa


revision = "3f7a9b2c4d6e"
down_revision = "c2f9d4e6a8b0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the GIN expression index used by prepared keyword search."""
    op.create_index(
        "ix_regulatory_filing_chunks_fts_english",
        "regulatory_filing_chunks",
        [sa.text("to_tsvector('english'::regconfig, chunk_content)")],
        postgresql_using="gin",
    )


def downgrade() -> None:
    """Remove the keyword index without changing immutable chunk evidence."""
    op.drop_index(
        "ix_regulatory_filing_chunks_fts_english",
        table_name="regulatory_filing_chunks",
    )
