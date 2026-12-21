"""Add per-chunk resumable leases for filing embeddings.

Revision ID: e1f2a3b4c5d6
Revises: d9e0f1a2b3c4
"""

from alembic import op
import sqlalchemy as sa


revision = "e1f2a3b4c5d6"
down_revision = "d9e0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Turn pending/failed vectors into independently leased work items."""
    table = "regulatory_filing_chunk_embeddings"
    op.drop_constraint("ck_regulatory_filing_chunk_embedding_lifecycle", table)
    op.add_column(table, sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False))
    op.add_column(table, sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(table, sa.Column("claim_token", sa.UUID(), nullable=True))
    op.add_column(table, sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(table, sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(table, sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(table, sa.Column("retryable", sa.Boolean(), nullable=True))
    op.execute(
        """
        UPDATE regulatory_filing_chunk_embeddings
        SET attempt_count = 1,
            claimed_at = COALESCE(embedded_at, created_at),
            started_at = COALESCE(embedded_at, created_at),
            finished_at = COALESCE(embedded_at, created_at),
            retryable = CASE WHEN embedding_status = 'failed' THEN TRUE ELSE NULL END
        WHERE embedding_status IN ('completed', 'failed')
        """
    )
    op.create_check_constraint("ck_regulatory_filing_chunk_embedding_attempt_count", table, "attempt_count >= 0")
    op.create_check_constraint(
        "ck_regulatory_filing_chunk_embedding_lifecycle", table,
        """
        (embedding_status = 'pending' AND embedding_vector IS NULL AND embedded_at IS NULL
         AND embedding_error_type IS NULL AND embedding_error_message IS NULL
         AND attempt_count = 0 AND claim_token IS NULL AND claim_expires_at IS NULL
         AND claimed_at IS NULL AND started_at IS NULL AND finished_at IS NULL AND retryable IS NULL)
        OR (embedding_status = 'running' AND embedding_vector IS NULL AND embedded_at IS NULL
            AND embedding_error_type IS NULL AND embedding_error_message IS NULL
            AND attempt_count > 0 AND claim_token IS NOT NULL AND claim_expires_at IS NOT NULL
            AND claimed_at IS NOT NULL AND started_at IS NOT NULL AND finished_at IS NULL AND retryable IS NULL)
        OR (embedding_status = 'completed' AND embedding_vector IS NOT NULL AND embedded_at IS NOT NULL
            AND embedding_error_type IS NULL AND embedding_error_message IS NULL
            AND attempt_count > 0 AND claim_token IS NULL AND claim_expires_at IS NULL
            AND claimed_at IS NOT NULL AND started_at IS NOT NULL AND finished_at IS NOT NULL AND retryable IS NULL)
        OR (embedding_status = 'failed' AND embedding_vector IS NULL AND embedded_at IS NULL
            AND embedding_error_type IS NOT NULL AND embedding_error_message IS NOT NULL
            AND attempt_count > 0 AND claim_token IS NULL AND claim_expires_at IS NULL
            AND claimed_at IS NOT NULL AND started_at IS NOT NULL AND finished_at IS NOT NULL AND retryable IS NOT NULL)
        """,
    )
    op.create_index("ix_regulatory_filing_chunk_embeddings_claimable", table, ["embedding_status", "claim_expires_at"])


def downgrade() -> None:
    """Refuse to discard durable lease and attempt history."""
    raise NotImplementedError("Embedding lease history cannot be safely discarded.")
