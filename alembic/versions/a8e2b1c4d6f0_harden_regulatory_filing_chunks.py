"""Harden empty chunk persistence and split embeddings into child rows.

Revision ID: a8e2b1c4d6f0
Revises: 665e587e8e97
"""

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector


revision = "a8e2b1c4d6f0"
down_revision = "665e587e8e97"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Evolve the initial empty chunk table into immutable evidence plus embeddings."""
    op.add_column(
        "regulatory_filing_chunks", sa.Column("chunk_id", sa.String(), nullable=True)
    )
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("filing_section", sa.String(), nullable=True),
    )
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("section_path", sa.String(), nullable=True),
    )
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("document_page_end", sa.Integer(), nullable=True),
    )
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("start_offset", sa.Integer(), nullable=True),
    )
    op.add_column(
        "regulatory_filing_chunks", sa.Column("end_offset", sa.Integer(), nullable=True)
    )
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("chunker_policy_id", sa.String(), nullable=True),
    )
    op.add_column(
        "regulatory_filing_chunks",
        sa.Column("chunker_policy_version", sa.String(), nullable=True),
    )
    for column in (
        "chunk_id",
        "filing_section",
        "section_path",
        "start_offset",
        "end_offset",
        "chunker_policy_id",
        "chunker_policy_version",
    ):
        op.alter_column("regulatory_filing_chunks", column, nullable=False)
    op.alter_column("regulatory_filing_chunks", "document_page", nullable=True)
    op.alter_column(
        "regulatory_filing_chunks",
        "document_page",
        new_column_name="document_page_start",
    )
    op.create_unique_constraint(
        "uq_regulatory_filing_chunk_id", "regulatory_filing_chunks", ["chunk_id"]
    )
    op.create_unique_constraint(
        "uq_regulatory_filing_chunk_artifact_section_index_policy",
        "regulatory_filing_chunks",
        [
            "document_id",
            "section_path",
            "chunk_index",
            "chunker_policy_id",
            "chunker_policy_version",
        ],
    )
    op.create_check_constraint(
        "ck_regulatory_filing_chunk_index",
        "regulatory_filing_chunks",
        "chunk_index >= 0",
    )
    op.create_check_constraint(
        "ck_regulatory_filing_chunk_offsets",
        "regulatory_filing_chunks",
        "start_offset >= 0 AND end_offset > start_offset",
    )
    op.create_index(
        "ix_regulatory_filing_chunks_filing_section",
        "regulatory_filing_chunks",
        ["filing_section"],
    )
    op.create_index(
        "ix_regulatory_filing_chunks_metadata",
        "regulatory_filing_chunks",
        ["chunk_metadata"],
        postgresql_using="gin",
    )

    op.create_table(
        "regulatory_filing_chunk_embeddings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("chunk_id", sa.String(), nullable=False),
        sa.Column("embedding_policy_id", sa.String(), nullable=False),
        sa.Column("embedding_policy_version", sa.String(), nullable=False),
        sa.Column("embedding_model", sa.Text(), nullable=False),
        sa.Column("embedding_model_revision", sa.String(), nullable=False),
        sa.Column("embedding_dimension", sa.Integer(), nullable=False),
        sa.Column("embedding_normalization", sa.String(), nullable=False),
        sa.Column("embedding_status", sa.String(), nullable=False),
        sa.Column("embedding_vector", Vector(), nullable=True),
        sa.Column("embedded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("embedding_error_type", sa.String(), nullable=True),
        sa.Column("embedding_error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chunk_id"], ["regulatory_filing_chunks.chunk_id"]),
        sa.UniqueConstraint(
            "chunk_id",
            "embedding_policy_id",
            "embedding_policy_version",
            "embedding_model",
            "embedding_model_revision",
            "embedding_dimension",
            "embedding_normalization",
            name="uq_regulatory_filing_chunk_embedding_policy",
        ),
        sa.CheckConstraint(
            """(embedding_status = 'pending' AND embedding_vector IS NULL AND embedded_at IS NULL AND embedding_error_type IS NULL AND embedding_error_message IS NULL) OR (embedding_status = 'completed' AND embedding_vector IS NOT NULL AND embedded_at IS NOT NULL AND embedding_error_type IS NULL AND embedding_error_message IS NULL) OR (embedding_status = 'failed' AND embedding_vector IS NULL AND embedded_at IS NULL AND embedding_error_type IS NOT NULL AND embedding_error_message IS NOT NULL)""",
            name="ck_regulatory_filing_chunk_embedding_lifecycle",
        ),
        sa.CheckConstraint(
            "embedding_vector IS NULL OR vector_dims(embedding_vector) = embedding_dimension",
            name="ck_regulatory_filing_chunk_embedding_dimension",
        ),
    )
    op.create_index(
        "ix_regulatory_filing_chunk_embeddings_chunk_id",
        "regulatory_filing_chunk_embeddings",
        ["chunk_id"],
    )
    op.create_index(
        "ix_regulatory_filing_chunk_embeddings_policy_lookup",
        "regulatory_filing_chunk_embeddings",
        [
            "embedding_status",
            "embedding_policy_id",
            "embedding_policy_version",
            "embedding_model",
            "embedding_model_revision",
        ],
    )
    op.drop_column("regulatory_filing_chunks", "embedding_vector")
    op.drop_column("regulatory_filing_chunks", "embedding_model")


def downgrade() -> None:
    """Refuse a lossy downgrade from many embedding representations to one."""
    raise NotImplementedError(
        "This migration cannot safely collapse multiple embedding representations."
    )
