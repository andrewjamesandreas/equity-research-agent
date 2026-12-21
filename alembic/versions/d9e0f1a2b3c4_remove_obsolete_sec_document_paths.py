"""Remove obsolete Bronze SEC and derived-document persistence paths.

Revision ID: d9e0f1a2b3c4
Revises: c7d8e9f0a1b2
"""

from alembic import op


revision = "d9e0f1a2b3c4"
down_revision = "c7d8e9f0a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve source evidence and contract to operation-owned chunks."""

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM bronze_sec_filing_documents AS legacy
                JOIN sec_filing_documents AS filing
                  ON filing.cik = legacy.cik
                 AND filing.accession_number = legacy.accession_number
                 AND filing.document_name = legacy.document_name
                JOIN documents AS document ON document.id = filing.id
                WHERE document.content_sha256 <> legacy.content_sha256
                   OR document.content_length <> legacy.content_length
            ) THEN
                RAISE EXCEPTION
                    'Legacy SEC evidence conflicts with its joined Document identity';
            END IF;
        END
        $$
        """
    )

    # Preserve any legacy rows written during the expand window. Joined rows
    # already copied by b4f1c2d3e5a6 are excluded by canonical SEC identity.
    op.execute(
        """
        INSERT INTO documents (
            document_type, object_key, object_uri, content_sha256,
            content_length, content_type, source_url, downloaded_at, ingested_at
        )
        SELECT
            'sec_filing', legacy.object_key, legacy.object_uri,
            legacy.content_sha256, legacy.content_length, legacy.content_type,
            legacy.source_url, legacy.downloaded_at, legacy.ingested_at
        FROM bronze_sec_filing_documents AS legacy
        WHERE NOT EXISTS (
            SELECT 1
            FROM sec_filing_documents AS filing
            WHERE filing.cik = legacy.cik
              AND filing.accession_number = legacy.accession_number
              AND filing.document_name = legacy.document_name
        )
        """
    )
    op.execute(
        """
        INSERT INTO sec_filing_documents (
            id, cik, accession_number, document_name, form_type,
            filing_date, submission_metadata
        )
        SELECT
            document.id, legacy.cik, legacy.accession_number,
            legacy.document_name, legacy.form_type, legacy.filing_date,
            legacy.submission_metadata
        FROM bronze_sec_filing_documents AS legacy
        JOIN documents AS document ON document.object_key = legacy.object_key
        WHERE NOT EXISTS (
            SELECT 1
            FROM sec_filing_documents AS filing
            WHERE filing.cik = legacy.cik
              AND filing.accession_number = legacy.accession_number
              AND filing.document_name = legacy.document_name
        )
        """
    )
    op.execute(
        """
        INSERT INTO sec_filing_document_research_jobs (
            filing_document_id, research_job_id
        )
        SELECT filing.id, association.research_job_id
        FROM bronze_sec_filing_document_research_jobs AS association
        JOIN bronze_sec_filing_documents AS legacy
          ON legacy.id = association.filing_document_id
        JOIN sec_filing_documents AS filing
          ON filing.cik = legacy.cik
         AND filing.accession_number = legacy.accession_number
         AND filing.document_name = legacy.document_name
        ON CONFLICT DO NOTHING
        """
    )

    # Artifact-backed chunks describe a retired projection and cannot be
    # assigned a complete whole-document policy without inventing provenance.
    op.execute(
        """
        DELETE FROM regulatory_filing_chunk_embeddings AS embedding
        USING regulatory_filing_chunks AS chunk
        WHERE embedding.chunk_id = chunk.chunk_id
          AND chunk.document_id IS NOT NULL
        """
    )
    op.execute("DELETE FROM regulatory_filing_chunks WHERE document_id IS NOT NULL")

    op.drop_constraint(
        "ck_regulatory_filing_chunk_exactly_one_lineage",
        "regulatory_filing_chunks",
        type_="check",
    )
    op.drop_constraint(
        "uq_regulatory_filing_chunk_artifact_section_index_policy",
        "regulatory_filing_chunks",
        type_="unique",
    )
    op.drop_constraint(
        "regulatory_filing_chunks_document_id_fkey",
        "regulatory_filing_chunks",
        type_="foreignkey",
    )
    op.drop_index(
        op.f("ix_regulatory_filing_chunks_document_id"),
        table_name="regulatory_filing_chunks",
    )
    op.drop_column("regulatory_filing_chunks", "document_id")
    op.alter_column("regulatory_filing_chunks", "chunking_operation_id", nullable=False)

    op.drop_table("derived_document_artifacts")
    op.drop_table("bronze_sec_filing_document_research_jobs")
    op.drop_table("bronze_sec_filing_documents")


def downgrade() -> None:
    """Refuse to recreate deleted projections and their retired chunks."""

    raise NotImplementedError(
        "This migration cannot restore obsolete SEC projections or derived chunks."
    )
