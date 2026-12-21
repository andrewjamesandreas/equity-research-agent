"""Add durable SEC filing processing jobs and their selected document sets.

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create durable job provenance before any SEC document acquisition occurs."""
    op.create_table(
        "sec_filing_processing_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("ticker", sa.String(length=10), nullable=False),
        sa.Column("filing_selection_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("chunking_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("embedding_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("research_job_id", sa.UUID(), nullable=True),
        sa.Column("status", sa.String(length=9), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_detail", sa.String(length=2000), nullable=True),
        sa.Column("selected_document_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_document_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedding_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("status IN ('pending', 'running', 'completed', 'failed')", name="ck_sec_filing_processing_job_status"),
        sa.ForeignKeyConstraint(["research_job_id"], ["research_job.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sec_filing_processing_jobs_ticker", "sec_filing_processing_jobs", ["ticker"])
    op.create_index("ix_sec_filing_processing_jobs_status", "sec_filing_processing_jobs", ["status"])
    op.create_index("ix_sec_filing_processing_jobs_user_id", "sec_filing_processing_jobs", ["user_id"])
    op.create_index("ix_sec_filing_processing_jobs_research_job_id", "sec_filing_processing_jobs", ["research_job_id"])
    op.create_table(
        "sec_filing_processing_job_documents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("processing_job_id", sa.UUID(), nullable=False),
        sa.Column("filing_document_id", sa.Integer(), nullable=True),
        sa.Column("cik", sa.String(length=10), nullable=False),
        sa.Column("accession_number", sa.String(), nullable=False),
        sa.Column("document_name", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["filing_document_id"], ["sec_filing_documents.id"]),
        sa.ForeignKeyConstraint(["processing_job_id"], ["sec_filing_processing_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("processing_job_id", "cik", "accession_number", "document_name", name="uq_sec_filing_processing_job_document_identity"),
    )
    op.create_index("ix_sec_filing_processing_job_documents_processing_job_id", "sec_filing_processing_job_documents", ["processing_job_id"])
    op.create_index("ix_sec_filing_processing_job_documents_filing_document_id", "sec_filing_processing_job_documents", ["filing_document_id"])


def downgrade() -> None:
    """Remove only the job bookkeeping; shared SEC evidence is untouched."""
    op.drop_table("sec_filing_processing_job_documents")
    op.drop_table("sec_filing_processing_jobs")
