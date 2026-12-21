"""Drop the unused SEC Filing Document to ResearchJob association table.

No code reads or writes this table. ResearchJobs reach shared SEC evidence
through their processing job's selected filing set. Downgrade recreates the
empty table as the document-inheritance migration defined it; the dropped
rows cannot be restored.

Revision ID: b3c213aa67af
Revises: 270e464519b5
"""

from alembic import op
import sqlalchemy as sa

revision = "b3c213aa67af"
down_revision = "270e464519b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop the association table."""
    op.drop_table("sec_filing_document_research_jobs")


def downgrade() -> None:
    """Recreate the empty association table."""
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
