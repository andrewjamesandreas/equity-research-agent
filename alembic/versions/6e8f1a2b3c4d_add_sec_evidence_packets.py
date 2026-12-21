"""Persist complete ResearchJob SEC evidence packets and cited selected chunks."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "6e8f1a2b3c4d"
down_revision = "0a9b8c7d6e5f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "sec_filing_processing_jobs_research_job_id_fkey",
        "sec_filing_processing_jobs", type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_sec_processing_job_research_job_cascade",
        "sec_filing_processing_jobs", "research_job",
        ["research_job_id"], ["id"], ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_research_job_id_sec_job", "research_job",
        ["id", "sec_filing_processing_job_id"],
    )
    op.create_unique_constraint(
        "uq_sec_processing_job_id_status", "sec_filing_processing_jobs", ["id", "status"],
    )
    op.create_unique_constraint(
        "uq_sec_filing_processing_job_selected_document",
        "sec_filing_processing_job_documents", ["processing_job_id", "filing_document_id"],
    )
    op.create_unique_constraint(
        "uq_sec_chunk_operation_document", "regulatory_filing_chunking_operations",
        ["id", "filing_document_id"],
    )
    op.create_unique_constraint(
        "uq_sec_chunk_operation", "regulatory_filing_chunks",
        ["chunk_id", "chunking_operation_id"],
    )

    op.create_table(
        "sec_evidence_packets",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("processing_job_id", sa.UUID(), nullable=False),
        sa.Column("processing_job_status", sa.String(9), nullable=False),
        sa.Column("question_set_id", sa.String(), nullable=False),
        sa.Column("question_set_version", sa.String(), nullable=False),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("question_set_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint(
            "research_job_id", "question_set_id", "question_set_version",
            name="uq_sec_evidence_packet_identity",
        ),
        sa.UniqueConstraint("id", "processing_job_id", name="uq_sec_packet_processing_job"),
        sa.CheckConstraint("processing_job_status = 'completed'", name="ck_sec_packet_completed_job"),
        sa.ForeignKeyConstraint(
            ["research_job_id", "processing_job_id"],
            ["research_job.id", "research_job.sec_filing_processing_job_id"],
            name="fk_sec_packet_authoritative_job", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["processing_job_id", "processing_job_status"],
            ["sec_filing_processing_jobs.id", "sec_filing_processing_jobs.status"],
            name="fk_sec_packet_completed_job", ondelete="CASCADE",
        ),
    )
    op.create_index("ix_sec_evidence_packets_research_job_id", "sec_evidence_packets", ["research_job_id"])

    op.create_table(
        "sec_evidence_packet_queries",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("packet_id", sa.UUID(), sa.ForeignKey("sec_evidence_packets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("question_id", sa.String(), nullable=False),
        sa.Column("query_id", sa.String(), nullable=False),
        sa.Column("query_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("outcome", sa.String(9), nullable=False),
        sa.UniqueConstraint("packet_id", "position", name="uq_sec_packet_query_position"),
        sa.UniqueConstraint("packet_id", "query_id", name="uq_sec_packet_query_id"),
        sa.UniqueConstraint("id", "packet_id", name="uq_sec_packet_query_packet"),
        sa.CheckConstraint("position >= 0", name="ck_sec_packet_query_position"),
        sa.CheckConstraint("outcome = 'succeeded'", name="ck_sec_packet_query_success"),
    )

    op.create_table(
        "sec_evidence_packet_citations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("query_id", sa.Integer(), nullable=False),
        sa.Column("packet_id", sa.UUID(), nullable=False),
        sa.Column("processing_job_id", sa.UUID(), nullable=False),
        sa.Column("filing_document_id", sa.Integer(), nullable=False),
        sa.Column("chunking_operation_id", sa.UUID(), nullable=False),
        sa.Column("chunk_id", sa.String(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("citation_snapshot", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint("query_id", "rank", name="uq_sec_packet_citation_rank"),
        sa.CheckConstraint("rank >= 0", name="ck_sec_packet_citation_rank"),
        sa.ForeignKeyConstraint(
            ["query_id", "packet_id"],
            ["sec_evidence_packet_queries.id", "sec_evidence_packet_queries.packet_id"],
            name="fk_sec_citation_packet_query", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["packet_id", "processing_job_id"],
            ["sec_evidence_packets.id", "sec_evidence_packets.processing_job_id"],
            name="fk_sec_citation_packet_job", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["processing_job_id", "filing_document_id"],
            ["sec_filing_processing_job_documents.processing_job_id", "sec_filing_processing_job_documents.filing_document_id"],
            name="fk_sec_citation_selected_document",
        ),
        sa.ForeignKeyConstraint(
            ["chunking_operation_id", "filing_document_id"],
            ["regulatory_filing_chunking_operations.id", "regulatory_filing_chunking_operations.filing_document_id"],
            name="fk_sec_citation_operation_document",
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id", "chunking_operation_id"],
            ["regulatory_filing_chunks.chunk_id", "regulatory_filing_chunks.chunking_operation_id"],
            name="fk_sec_citation_chunk_operation",
        ),
    )


def downgrade() -> None:
    op.drop_table("sec_evidence_packet_citations")
    op.drop_table("sec_evidence_packet_queries")
    op.drop_index("ix_sec_evidence_packets_research_job_id", table_name="sec_evidence_packets")
    op.drop_table("sec_evidence_packets")
    op.drop_constraint("uq_sec_chunk_operation", "regulatory_filing_chunks", type_="unique")
    op.drop_constraint("uq_sec_chunk_operation_document", "regulatory_filing_chunking_operations", type_="unique")
    op.drop_constraint("uq_sec_filing_processing_job_selected_document", "sec_filing_processing_job_documents", type_="unique")
    op.drop_constraint("uq_research_job_id_sec_job", "research_job", type_="unique")
    op.drop_constraint("uq_sec_processing_job_id_status", "sec_filing_processing_jobs", type_="unique")
    op.drop_constraint("fk_sec_processing_job_research_job_cascade", "sec_filing_processing_jobs", type_="foreignkey")
    op.create_foreign_key(
        "sec_filing_processing_jobs_research_job_id_fkey",
        "sec_filing_processing_jobs", "research_job", ["research_job_id"], ["id"],
    )
