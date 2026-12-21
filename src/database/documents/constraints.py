"""Named database constraints for document evidence and processing lifecycles."""

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint


def unique_sec_filing_document_identity_constraint() -> UniqueConstraint:
    """Ensure one Document exists for each canonical SEC document identity."""

    return UniqueConstraint(
        "cik",
        "accession_number",
        "document_name",
        name="uq_sec_filing_document_identity",
    )


def unique_regulatory_filing_chunk_id_constraint() -> UniqueConstraint:
    """Ensure every deterministic filing chunk ID is globally unique."""

    return UniqueConstraint("chunk_id", name="uq_regulatory_filing_chunk_id")


def unique_regulatory_filing_chunk_operation_identity_constraint() -> UniqueConstraint:
    """Prevent duplicate structural positions within one Filing Chunk Set."""

    return UniqueConstraint(
        "chunking_operation_id",
        "section_path",
        "chunk_index",
        name="uq_regulatory_filing_chunk_operation_section_index",
    )


def unique_regulatory_filing_chunking_operation_constraint() -> UniqueConstraint:
    """Identify one operation by source Document and complete chunking policy."""

    return UniqueConstraint(
        "filing_document_id",
        "chunker_policy_id",
        "chunker_policy_version",
        "chunker_strategy",
        "chunker_tokenizer",
        "chunker_max_tokens",
        "chunker_overlap_tokens",
        "generation",
        name="uq_regulatory_filing_chunking_operation_identity",
    )


def unique_regulatory_filing_chunk_embedding_policy_constraint() -> UniqueConstraint:
    """Allow one vector representation per chunk and exact embedding policy."""

    return UniqueConstraint(
        "chunk_id",
        "embedding_policy_id",
        "embedding_policy_version",
        "embedding_model",
        "embedding_model_revision",
        "embedding_dimension",
        "embedding_normalization",
        name="uq_regulatory_filing_chunk_embedding_policy",
    )


def regulatory_filing_chunking_lifecycle_constraint() -> CheckConstraint:
    """Require a consistent claim, timing, result, and error state for each chunking status."""

    return CheckConstraint(
        """
        (
            status = 'pending'
            AND attempt_count = 0
            AND claim_token IS NULL
            AND claim_expires_at IS NULL
            AND claimed_at IS NULL
            AND started_at IS NULL
            AND finished_at IS NULL
            AND retryable IS NULL
            AND error_type IS NULL
            AND error_message IS NULL
            AND chunk_count IS NULL
        )
        OR (
            status = 'running'
            AND attempt_count > 0
            AND claim_token IS NOT NULL
            AND claim_expires_at IS NOT NULL
            AND claimed_at IS NOT NULL
            AND started_at IS NOT NULL
            AND finished_at IS NULL
            AND retryable IS NULL
            AND error_type IS NULL
            AND error_message IS NULL
            AND chunk_count IS NULL
        )
        OR (
            status = 'completed'
            AND attempt_count > 0
            AND claim_token IS NULL
            AND claim_expires_at IS NULL
            AND claimed_at IS NOT NULL
            AND started_at IS NOT NULL
            AND finished_at IS NOT NULL
            AND retryable IS NULL
            AND error_type IS NULL
            AND error_message IS NULL
            AND chunk_count IS NOT NULL
        )
        OR (
            status = 'failed'
            AND attempt_count > 0
            AND claim_token IS NULL
            AND claim_expires_at IS NULL
            AND claimed_at IS NOT NULL
            AND started_at IS NOT NULL
            AND finished_at IS NOT NULL
            AND retryable IS NOT NULL
            AND error_type IS NOT NULL
            AND error_message IS NOT NULL
            AND chunk_count IS NULL
        )
        """,
        name="ck_regulatory_filing_chunking_operation_lifecycle",
    )


def regulatory_filing_chunk_embedding_lifecycle_constraint() -> CheckConstraint:
    """Require a consistent vector, claim, timing, and error state for each embedding status."""

    return CheckConstraint(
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
        name="ck_regulatory_filing_chunk_embedding_lifecycle",
    )


def sec_packet_authoritative_job_constraint() -> ForeignKeyConstraint:
    """Bind the packet to the processing job designated by its research job."""

    return ForeignKeyConstraint(
        ["research_job_id", "processing_job_id"],
        ["research_job.id", "research_job.sec_filing_processing_job_id"],
        name="fk_sec_packet_authoritative_job",
        ondelete="CASCADE",
    )


def sec_packet_completed_job_constraint() -> ForeignKeyConstraint:
    """Allow a packet only while its processing job has completed."""

    return ForeignKeyConstraint(
        ["processing_job_id", "processing_job_status"],
        ["sec_filing_processing_jobs.id", "sec_filing_processing_jobs.status"],
        name="fk_sec_packet_completed_job",
        ondelete="CASCADE",
    )


def sec_citation_packet_query_constraint() -> ForeignKeyConstraint:
    """Require the cited query to belong to this packet."""

    return ForeignKeyConstraint(
        ["query_id", "packet_id"],
        ["sec_evidence_packet_queries.id", "sec_evidence_packet_queries.packet_id"],
        ondelete="CASCADE",
        name="fk_sec_citation_packet_query",
    )


def sec_citation_packet_job_constraint() -> ForeignKeyConstraint:
    """Require the citation to use the packet processing job."""

    return ForeignKeyConstraint(
        ["packet_id", "processing_job_id"],
        ["sec_evidence_packets.id", "sec_evidence_packets.processing_job_id"],
        ondelete="CASCADE",
        name="fk_sec_citation_packet_job",
    )


def sec_citation_selected_document_constraint() -> ForeignKeyConstraint:
    """Require the cited filing to be in the processing job selected set."""

    return ForeignKeyConstraint(
        ["processing_job_id", "filing_document_id"],
        [
            "sec_filing_processing_job_documents.processing_job_id",
            "sec_filing_processing_job_documents.filing_document_id",
        ],
        name="fk_sec_citation_selected_document",
    )


def sec_citation_operation_document_constraint() -> ForeignKeyConstraint:
    """Require the chunking operation to belong to the cited filing."""

    return ForeignKeyConstraint(
        ["chunking_operation_id", "filing_document_id"],
        [
            "regulatory_filing_chunking_operations.id",
            "regulatory_filing_chunking_operations.filing_document_id",
        ],
        name="fk_sec_citation_operation_document",
    )


def sec_citation_chunk_operation_constraint() -> ForeignKeyConstraint:
    """Require the cited chunk to belong to the cited chunking operation."""

    return ForeignKeyConstraint(
        ["chunk_id", "chunking_operation_id"],
        [
            "regulatory_filing_chunks.chunk_id",
            "regulatory_filing_chunks.chunking_operation_id",
        ],
        name="fk_sec_citation_chunk_operation",
    )
