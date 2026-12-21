"""Add Document joined inheritance and preserve Bronze SEC evidence.

Revision ID: b4f1c2d3e5a6
Revises: a8e2b1c4d6f0
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "b4f1c2d3e5a6"
down_revision = "a8e2b1c4d6f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the joined hierarchy and copy existing evidence without mutation."""
    op.create_table(
        "documents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("document_type", sa.String(), nullable=False),
        sa.Column("object_key", sa.String(), nullable=False),
        sa.Column("object_uri", sa.String(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("content_length", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(), nullable=True),
        sa.Column("source_url", sa.String(), nullable=False),
        sa.Column("downloaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "document_type IN ('document', 'sec_filing')",
            name="ck_documents_document_type",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("object_key"),
    )
    op.create_index(
        op.f("ix_documents_content_sha256"),
        "documents",
        ["content_sha256"],
    )
    op.create_index(
        op.f("ix_documents_document_type"),
        "documents",
        ["document_type"],
    )

    op.create_table(
        "sec_filing_documents",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("cik", sa.String(length=10), nullable=False),
        sa.Column("accession_number", sa.String(), nullable=False),
        sa.Column("document_name", sa.String(), nullable=False),
        sa.Column("form_type", sa.String(), nullable=False),
        sa.Column("filing_date", sa.Date(), nullable=False),
        sa.Column(
            "submission_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            comment=(
                "Validated SEC submission-row metadata used to select the document; "
                "raw document bytes are stored in object storage."
            ),
        ),
        sa.ForeignKeyConstraint(["id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "cik",
            "accession_number",
            "document_name",
            name="uq_sec_filing_document_identity",
        ),
    )
    op.create_index(
        op.f("ix_sec_filing_documents_accession_number"),
        "sec_filing_documents",
        ["accession_number"],
    )
    op.create_index(
        op.f("ix_sec_filing_documents_cik"),
        "sec_filing_documents",
        ["cik"],
    )
    op.create_index(
        op.f("ix_sec_filing_documents_filing_date"),
        "sec_filing_documents",
        ["filing_date"],
    )
    op.create_index(
        op.f("ix_sec_filing_documents_form_type"),
        "sec_filing_documents",
        ["form_type"],
    )

    op.create_table(
        "sec_filing_document_research_jobs",
        sa.Column("filing_document_id", sa.Integer(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(
            ["filing_document_id"],
            ["sec_filing_documents.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["research_job.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("filing_document_id", "research_job_id"),
    )

    op.execute(
        """
        INSERT INTO documents (
            id,
            document_type,
            object_key,
            object_uri,
            content_sha256,
            content_length,
            content_type,
            source_url,
            downloaded_at,
            ingested_at
        )
        SELECT
            id,
            'sec_filing',
            object_key,
            object_uri,
            content_sha256,
            content_length,
            content_type,
            source_url,
            downloaded_at,
            ingested_at
        FROM bronze_sec_filing_documents
        """
    )
    op.execute(
        """
        INSERT INTO sec_filing_documents (
            id,
            cik,
            accession_number,
            document_name,
            form_type,
            filing_date,
            submission_metadata
        )
        SELECT
            id,
            cik,
            accession_number,
            document_name,
            form_type,
            filing_date,
            submission_metadata
        FROM bronze_sec_filing_documents
        """
    )
    op.execute(
        """
        INSERT INTO sec_filing_document_research_jobs (
            filing_document_id,
            research_job_id
        )
        SELECT filing_document_id, research_job_id
        FROM bronze_sec_filing_document_research_jobs
        """
    )
    op.execute(
        """
        SELECT setval(
            pg_get_serial_sequence('documents', 'id'),
            COALESCE(MAX(id), 1),
            MAX(id) IS NOT NULL
        )
        FROM documents
        """
    )


def downgrade() -> None:
    """Remove the expand-phase hierarchy while retaining the Bronze source."""
    op.drop_table("sec_filing_document_research_jobs")
    op.drop_index(
        op.f("ix_sec_filing_documents_form_type"),
        table_name="sec_filing_documents",
    )
    op.drop_index(
        op.f("ix_sec_filing_documents_filing_date"),
        table_name="sec_filing_documents",
    )
    op.drop_index(
        op.f("ix_sec_filing_documents_cik"), table_name="sec_filing_documents"
    )
    op.drop_index(
        op.f("ix_sec_filing_documents_accession_number"),
        table_name="sec_filing_documents",
    )
    op.drop_table("sec_filing_documents")
    op.drop_index(op.f("ix_documents_document_type"), table_name="documents")
    op.drop_index(op.f("ix_documents_content_sha256"), table_name="documents")
    op.drop_table("documents")
