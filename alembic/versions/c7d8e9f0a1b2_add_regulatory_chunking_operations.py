"""Add durable whole-document regulatory filing chunking operations.

Revision ID: c7d8e9f0a1b2
Revises: b4f1c2d3e5a6
"""

from alembic import op
import sqlalchemy as sa


revision = "c7d8e9f0a1b2"
down_revision = "b4f1c2d3e5a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add operation leases and an operation-owned chunk lineage."""

    op.create_table(
        "regulatory_filing_chunking_operations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("filing_document_id", sa.Integer(), nullable=False),
        sa.Column("chunker_policy_id", sa.String(), nullable=False),
        sa.Column("chunker_policy_version", sa.String(), nullable=False),
        sa.Column("chunker_strategy", sa.String(), nullable=False),
        sa.Column("chunker_tokenizer", sa.String(), nullable=False),
        sa.Column("chunker_max_tokens", sa.Integer(), nullable=False),
        sa.Column("chunker_overlap_tokens", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_token", sa.UUID(), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=True),
        sa.Column("error_type", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.String(length=2000), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_regulatory_filing_chunking_operation_attempt_count",
        ),
        sa.CheckConstraint(
            "chunk_count IS NULL OR chunk_count >= 0",
            name="ck_regulatory_filing_chunking_operation_chunk_count",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="ck_regulatory_filing_chunking_operation_status",
        ),
        sa.CheckConstraint(
            """
            (status = 'pending' AND attempt_count = 0 AND claim_token IS NULL
             AND claim_expires_at IS NULL AND claimed_at IS NULL
             AND started_at IS NULL AND finished_at IS NULL AND retryable IS NULL
             AND error_type IS NULL AND error_message IS NULL AND chunk_count IS NULL)
            OR
            (status = 'running' AND attempt_count > 0 AND claim_token IS NOT NULL
             AND claim_expires_at IS NOT NULL AND claimed_at IS NOT NULL
             AND started_at IS NOT NULL AND finished_at IS NULL AND retryable IS NULL
             AND error_type IS NULL AND error_message IS NULL AND chunk_count IS NULL)
            OR
            (status = 'completed' AND attempt_count > 0 AND claim_token IS NULL
             AND claim_expires_at IS NULL AND claimed_at IS NOT NULL
             AND started_at IS NOT NULL AND finished_at IS NOT NULL AND retryable IS NULL
             AND error_type IS NULL AND error_message IS NULL AND chunk_count IS NOT NULL)
            OR
            (status = 'failed' AND attempt_count > 0 AND claim_token IS NULL
             AND claim_expires_at IS NULL AND claimed_at IS NOT NULL
             AND started_at IS NOT NULL AND finished_at IS NOT NULL AND retryable IS NOT NULL
             AND error_type IS NOT NULL AND error_message IS NOT NULL AND chunk_count IS NULL)
            """,
            name="ck_regulatory_filing_chunking_operation_lifecycle",
        ),
        sa.ForeignKeyConstraint(
            ["filing_document_id"], ["sec_filing_documents.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "filing_document_id",
            "chunker_policy_id",
            "chunker_policy_version",
            "chunker_strategy",
            "chunker_tokenizer",
            "chunker_max_tokens",
            "chunker_overlap_tokens",
            name="uq_regulatory_filing_chunking_operation_identity",
        ),
    )
    for column in (
        "filing_document_id",
        "status",
        "claim_token",
        "claim_expires_at",
    ):
        op.create_index(
            op.f(f"ix_regulatory_filing_chunking_operations_{column}"),
            "regulatory_filing_chunking_operations",
            [column],
        )

    op.alter_column("regulatory_filing_chunks", "document_id", nullable=True)
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("chunking_operation_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        "fk_regulatory_filing_chunks_chunking_operation_id",
        "regulatory_filing_chunks",
        "regulatory_filing_chunking_operations",
        ["chunking_operation_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        op.f("ix_regulatory_filing_chunks_chunking_operation_id"),
        "regulatory_filing_chunks",
        ["chunking_operation_id"],
    )
    op.create_unique_constraint(
        "uq_regulatory_filing_chunk_operation_section_index",
        "regulatory_filing_chunks",
        ["chunking_operation_id", "section_path", "chunk_index"],
    )
    op.create_check_constraint(
        "ck_regulatory_filing_chunk_exactly_one_lineage",
        "regulatory_filing_chunks",
        "(chunking_operation_id IS NULL) <> (document_id IS NULL)",
    )


def downgrade() -> None:
    """Remove direct operation lineage while preserving legacy artifact chunks."""

    op.drop_constraint(
        "ck_regulatory_filing_chunk_exactly_one_lineage",
        "regulatory_filing_chunks",
        type_="check",
    )
    op.drop_constraint(
        "uq_regulatory_filing_chunk_operation_section_index",
        "regulatory_filing_chunks",
        type_="unique",
    )
    op.drop_index(
        op.f("ix_regulatory_filing_chunks_chunking_operation_id"),
        table_name="regulatory_filing_chunks",
    )
    op.drop_constraint(
        "fk_regulatory_filing_chunks_chunking_operation_id",
        "regulatory_filing_chunks",
        type_="foreignkey",
    )
    op.drop_column("regulatory_filing_chunks", "chunking_operation_id")
    op.alter_column("regulatory_filing_chunks", "document_id", nullable=False)
    op.drop_table("regulatory_filing_chunking_operations")
