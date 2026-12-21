"""Align filing chunk embedding normalization with its Boolean ORM mapping.

Revision ID: 9d6f3a2b1c40
Revises: 8c5d6e7f9012
"""

from alembic import op
import sqlalchemy as sa


revision = "9d6f3a2b1c40"
down_revision = "8c5d6e7f9012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "regulatory_filing_chunk_embeddings",
        "embedding_normalization",
        existing_type=sa.String(),
        type_=sa.Boolean(),
        existing_nullable=False,
        postgresql_using="embedding_normalization::boolean",
    )


def downgrade() -> None:
    op.alter_column(
        "regulatory_filing_chunk_embeddings",
        "embedding_normalization",
        existing_type=sa.Boolean(),
        type_=sa.String(),
        existing_nullable=False,
        postgresql_using="embedding_normalization::text",
    )
