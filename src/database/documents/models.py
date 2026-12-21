"""Document-layer models for source evidence and retrieval representations."""

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum as SqlEnum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, CreatedAtMixin
from database.documents import constraints


class SecRetrievalConfiguration(Base, CreatedAtMixin):
    """Registered execution snapshot and origin in an explicit ownership scope."""

    __tablename__ = "sec_retrieval_configurations"
    __table_args__ = (
        UniqueConstraint(
            "id", "execution_digest", name="uq_sec_configuration_id_digest"
        ),
        CheckConstraint(
            "(scope = 'application_default' AND owner_user_id IS NULL) OR "
            "(scope = 'user_private' AND owner_user_id IS NOT NULL)",
            name="ck_sec_retrieval_configuration_scope",
        ),
        CheckConstraint(
            "execution_digest ~ '^[0-9a-f]{64}$'",
            name="ck_sec_retrieval_configuration_digest",
        ),
        CheckConstraint(
            "length(btrim(configuration_id)) > 0 AND length(btrim(version)) > 0",
            name="ck_sec_retrieval_configuration_identity",
        ),
        UniqueConstraint(
            "scope",
            "owner_user_id",
            "configuration_id",
            "version",
            "provenance",
            name="uq_sec_retrieval_configuration_record",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    configuration_id: Mapped[str] = mapped_column(String)
    version: Mapped[str] = mapped_column(String)
    execution_settings: Mapped[dict[str, Any]] = mapped_column(JSONB)
    execution_digest: Mapped[str] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="RESTRICT"), nullable=True
    )
    provenance: Mapped[dict[str, Any]] = mapped_column(JSONB)


class DocumentType(StrEnum):
    """Supported discriminator values for persisted Documents."""

    DOCUMENT = "document"
    SEC_FILING = "sec_filing"


class Document(Base):
    """Immutable object-backed source evidence shared by document subtypes."""

    __tablename__ = "documents"
    __mapper_args__ = {
        "polymorphic_on": "document_type",
        "polymorphic_identity": DocumentType.DOCUMENT,
        "with_polymorphic": "*",
    }

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_type: Mapped[DocumentType] = mapped_column(
        SqlEnum(
            DocumentType,
            name="ck_documents_document_type",
            native_enum=False,
            # The migrations created an unbounded VARCHAR; the check constraint
            # and Python-side validation enforce the allowed values.
            length=None,
            create_constraint=True,
            validate_strings=True,
            values_callable=lambda enum_type: [member.value for member in enum_type],
        ),
        index=True,
    )
    object_key: Mapped[str] = mapped_column(String, unique=True)
    object_uri: Mapped[str] = mapped_column(String)
    content_sha256: Mapped[str] = mapped_column(String(64), index=True)
    content_length: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String, nullable=True)
    source_url: Mapped[str] = mapped_column(String)
    downloaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SecFilingDocument(Document):
    """SEC-specific metadata joined to an immutable Document identity."""

    __tablename__ = "sec_filing_documents"
    __table_args__ = (constraints.unique_sec_filing_document_identity_constraint(),)
    __mapper_args__ = {"polymorphic_identity": DocumentType.SEC_FILING}

    id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    cik: Mapped[str] = mapped_column(String(10), index=True)
    accession_number: Mapped[str] = mapped_column(String, index=True)
    document_name: Mapped[str] = mapped_column(String)
    form_type: Mapped[str] = mapped_column(String, index=True)
    filing_date: Mapped[date] = mapped_column(Date, index=True)
    submission_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        comment=(
            "Validated SEC submission-row metadata used to select the document; "
            "raw document bytes are stored in object storage."
        ),
    )


class RegulatoryFilingChunkEmbeddingStatus(StrEnum):
    """Lifecycle state of the policy-selected embedding for a chunk."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class SecFilingProcessingJobStatus(StrEnum):
    """Lifecycle of one ticker-scoped SEC evidence preparation request."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class UnsearchableFilingCause(StrEnum):
    """Why a job's unsearchable filing could not be made searchable.

    A null cause means the filing could not be prepared for search.
    """

    SEC_UNAVAILABLE = "sec_unavailable"


class SecFilingProcessingJob(Base, CreatedAtMixin):
    """Durable request to prepare one complete policy-selected Filing Set."""

    __tablename__ = "sec_filing_processing_jobs"
    __table_args__ = (
        CheckConstraint(
            "status <> 'running' OR required_parser_version IS NULL OR worker_parser_version IS NOT DISTINCT FROM required_parser_version",
            name="ck_sec_processing_job_parser_claim",
        ),
        UniqueConstraint(
            "research_job_id", name="uq_sec_filing_processing_jobs_research_job_id"
        ),
        UniqueConstraint(
            "research_job_id",
            "id",
            name="uq_sec_filing_processing_jobs_research_job_id_id",
        ),
        UniqueConstraint("id", "status", name="uq_sec_processing_job_id_status"),
        CheckConstraint(
            "unsearchable_cause IN ('sec_unavailable')",
            name="ck_sec_processing_job_unsearchable_cause",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    ticker: Mapped[str] = mapped_column(String(10), index=True)
    filing_selection_policy: Mapped[dict[str, Any]] = mapped_column(JSONB)
    required_parser_version: Mapped[str | None] = mapped_column(String(80))
    worker_parser_version: Mapped[str | None] = mapped_column(String(80))
    chunking_policy: Mapped[dict[str, Any]] = mapped_column(JSONB)
    embedding_policy: Mapped[dict[str, Any]] = mapped_column(JSONB)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id"), nullable=True, index=True
    )
    research_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "research_job.id",
            ondelete="CASCADE",
            name="fk_sec_processing_job_research_job_cascade",
        ),
        nullable=True,
        index=True,
    )
    status: Mapped[SecFilingProcessingJobStatus] = mapped_column(
        SqlEnum(
            SecFilingProcessingJobStatus,
            name="ck_sec_filing_processing_job_status",
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=lambda enum_type: [member.value for member in enum_type],
        ),
        default=SecFilingProcessingJobStatus.PENDING,
        index=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_detail: Mapped[str | None] = mapped_column(String(2000))
    unsearchable_accession: Mapped[str | None] = mapped_column(String(20))
    unsearchable_cause: Mapped[UnsearchableFilingCause | None] = mapped_column(
        String(40)
    )
    # Policy-selected documents SEC kept failing to serve; they are removed from
    # the Selected Filing Set and recorded here with their identity and reason.
    unavailable_filings: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    selected_document_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    processed_document_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    embedding_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    selected_documents: Mapped[list["SecFilingProcessingJobDocument"]] = relationship(
        "SecFilingProcessingJobDocument",
        back_populates="processing_job",
        cascade="all, delete-orphan",
    )


class SecFilingProcessingJobDocument(Base, CreatedAtMixin):
    """One policy-selected document identity, before or after durable ingestion."""

    __tablename__ = "sec_filing_processing_job_documents"
    __table_args__ = (
        UniqueConstraint(
            "processing_job_id",
            "cik",
            "accession_number",
            "document_name",
            name="uq_sec_filing_processing_job_document_identity",
        ),
        UniqueConstraint(
            "processing_job_id",
            "filing_document_id",
            name="uq_sec_filing_processing_job_selected_document",
        ),
        ForeignKeyConstraint(
            ["chunking_operation_id", "filing_document_id"],
            [
                "regulatory_filing_chunking_operations.id",
                "regulatory_filing_chunking_operations.filing_document_id",
            ],
            name="fk_sec_selected_chunk_operation",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    processing_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sec_filing_processing_jobs.id", ondelete="CASCADE"), index=True
    )
    chunking_operation_id: Mapped[uuid.UUID | None] = mapped_column()
    parser_version: Mapped[str | None] = mapped_column(String(80))
    filing_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("sec_filing_documents.id"), nullable=True, index=True
    )
    cik: Mapped[str] = mapped_column(String(10))
    accession_number: Mapped[str] = mapped_column(String)
    document_name: Mapped[str] = mapped_column(String)

    processing_job: Mapped[SecFilingProcessingJob] = relationship(
        "SecFilingProcessingJob", back_populates="selected_documents"
    )
    filing_document: Mapped[SecFilingDocument | None] = relationship(
        "SecFilingDocument"
    )


class RegulatoryFilingChunkingOperationStatus(StrEnum):
    """Durable lifecycle state for a complete Filing Chunk Set."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class RegulatoryFilingChunkingOperation(Base, CreatedAtMixin):
    """Durable production lifecycle for one complete Filing Chunk Set."""

    __tablename__ = "regulatory_filing_chunking_operations"
    __table_args__ = (
        constraints.unique_regulatory_filing_chunking_operation_constraint(),
        UniqueConstraint(
            "id", "filing_document_id", name="uq_sec_chunk_operation_document"
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_regulatory_filing_chunking_operation_attempt_count",
        ),
        CheckConstraint(
            "chunk_count IS NULL OR chunk_count >= 0",
            name="ck_regulatory_filing_chunking_operation_chunk_count",
        ),
        constraints.regulatory_filing_chunking_lifecycle_constraint(),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    generation: Mapped[int] = mapped_column(Integer, server_default="0")
    verified_parser_version: Mapped[str | None] = mapped_column(String(80))
    parser_attempt: Mapped[int | None] = mapped_column(Integer)
    parser_version: Mapped[str | None] = mapped_column(String(80))
    filing_document_id: Mapped[int] = mapped_column(
        ForeignKey("sec_filing_documents.id", ondelete="CASCADE"), index=True
    )
    chunker_policy_id: Mapped[str] = mapped_column(String)
    chunker_policy_version: Mapped[str] = mapped_column(String)
    chunker_strategy: Mapped[str] = mapped_column(String)
    chunker_tokenizer: Mapped[str] = mapped_column(String)
    chunker_max_tokens: Mapped[int] = mapped_column(Integer)
    chunker_overlap_tokens: Mapped[int] = mapped_column(Integer)
    status: Mapped[RegulatoryFilingChunkingOperationStatus] = mapped_column(
        SqlEnum(
            RegulatoryFilingChunkingOperationStatus,
            name="ck_regulatory_filing_chunking_operation_status",
            native_enum=False,
            # The migrations created an unbounded VARCHAR; the check constraint
            # and Python-side validation enforce the allowed values.
            length=None,
            create_constraint=True,
            validate_strings=True,
            values_callable=lambda enum_type: [member.value for member in enum_type],
        ),
        default=RegulatoryFilingChunkingOperationStatus.PENDING,
        index=True,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    claim_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True, index=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    review_detail: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    chunk_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    filing_document: Mapped[SecFilingDocument] = relationship("SecFilingDocument")
    chunks: Mapped[list["RegulatoryFilingChunks"]] = relationship(
        "RegulatoryFilingChunks",
        back_populates="chunking_operation",
        cascade="all, delete-orphan",
    )


class RegulatoryFilingChunks(Base, CreatedAtMixin):
    """Immutable filing chunk text and provenance."""

    __tablename__ = "regulatory_filing_chunks"
    __table_args__ = (
        constraints.unique_regulatory_filing_chunk_id_constraint(),
        UniqueConstraint(
            "chunk_id", "chunking_operation_id", name="uq_sec_chunk_operation"
        ),
        constraints.unique_regulatory_filing_chunk_operation_identity_constraint(),
        CheckConstraint("chunk_index >= 0", name="ck_regulatory_filing_chunk_index"),
        CheckConstraint(
            "start_offset >= 0 AND end_offset > start_offset",
            name="ck_regulatory_filing_chunk_offsets",
        ),
        Index(
            "ix_regulatory_filing_chunks_metadata",
            "chunk_metadata",
            postgresql_using="gin",
        ),
        Index(
            "ix_regulatory_filing_chunks_fts_english",
            text("to_tsvector('english'::regconfig, chunk_content)"),
            postgresql_using="gin",
        ).ddl_if(dialect="postgresql"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chunk_id: Mapped[str] = mapped_column(String, nullable=False)
    chunking_operation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "regulatory_filing_chunking_operations.id",
            ondelete="CASCADE",
            name="fk_regulatory_filing_chunks_chunking_operation_id",
        ),
        index=True,
    )
    filing_section: Mapped[str] = mapped_column(String, index=True)
    section_path: Mapped[str] = mapped_column(String)
    document_page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    document_page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    start_offset: Mapped[int] = mapped_column(Integer)
    end_offset: Mapped[int] = mapped_column(Integer)
    chunk_index: Mapped[int] = mapped_column(Integer)
    chunk_content: Mapped[str] = mapped_column(Text)
    chunk_metadata: Mapped[dict] = mapped_column(JSONB, default=dict)
    citation_spans: Mapped[dict | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="Versioned filing structure saved when the chunk was published",
    )

    chunker_policy_id: Mapped[str] = mapped_column(String)
    chunker_policy_version: Mapped[str] = mapped_column(String)

    chunking_operation: Mapped["RegulatoryFilingChunkingOperation"] = relationship(
        "RegulatoryFilingChunkingOperation", back_populates="chunks"
    )
    embeddings: Mapped[list["RegulatoryFilingChunkEmbedding"]] = relationship(
        "RegulatoryFilingChunkEmbedding", back_populates="chunk"
    )


class RegulatoryFilingChunkEmbedding(Base, CreatedAtMixin):
    """One policy-specific vector representation of an immutable filing chunk."""

    __tablename__ = "regulatory_filing_chunk_embeddings"
    __table_args__ = (
        constraints.unique_regulatory_filing_chunk_embedding_policy_constraint(),
        constraints.regulatory_filing_chunk_embedding_lifecycle_constraint(),
        CheckConstraint(
            "embedding_vector IS NULL OR vector_dims(embedding_vector) = embedding_dimension",
            name="ck_regulatory_filing_chunk_embedding_dimension",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_regulatory_filing_chunk_embedding_attempt_count",
        ),
        Index(
            "ix_regulatory_filing_chunk_embeddings_claimable",
            "embedding_status",
            "claim_expires_at",
        ),
        Index(
            "ix_regulatory_filing_chunk_embeddings_policy_lookup",
            "embedding_status",
            "embedding_policy_id",
            "embedding_policy_version",
            "embedding_model",
            "embedding_model_revision",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chunk_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("regulatory_filing_chunks.chunk_id"),
        index=True,
    )
    embedding_policy_id: Mapped[str] = mapped_column(String)
    embedding_policy_version: Mapped[str] = mapped_column(String)
    embedding_model: Mapped[str] = mapped_column(Text)
    embedding_model_revision: Mapped[str] = mapped_column(String)
    embedding_dimension: Mapped[int] = mapped_column(Integer)
    embedding_normalization: Mapped[bool] = mapped_column(Boolean)
    embedding_status: Mapped[RegulatoryFilingChunkEmbeddingStatus] = mapped_column(
        String, default=RegulatoryFilingChunkEmbeddingStatus.PENDING
    )
    embedding_vector: Mapped[list[float] | None] = mapped_column(Vector, nullable=True)
    embedded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    embedding_error_type: Mapped[str | None] = mapped_column(String, nullable=True)
    embedding_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    chunk: Mapped[RegulatoryFilingChunks] = relationship(
        "RegulatoryFilingChunks", back_populates="embeddings"
    )


class SecRetrievalScope(Base, CreatedAtMixin):
    """One permanent latest-filings pin per ResearchJob, published after preparation."""

    __tablename__ = "sec_retrieval_scopes"
    __table_args__ = (
        UniqueConstraint("research_job_id", name="uq_sec_retrieval_scope_job"),
        UniqueConstraint(
            "id", "research_job_id", name="uq_sec_retrieval_scope_identity"
        ),
        ForeignKeyConstraint(
            ["research_job_id", "processing_job_id"],
            ["research_job.id", "research_job.sec_filing_processing_job_id"],
            name="fk_sec_scope_authoritative_job",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["research_job_id", "configuration_record_id"],
            ["research_job.id", "research_job.sec_retrieval_configuration_id"],
            name="fk_sec_scope_configuration",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["configuration_record_id", "configuration_execution_digest"],
            [
                "sec_retrieval_configurations.id",
                "sec_retrieval_configurations.execution_digest",
            ],
            name="fk_sec_scope_configuration_digest",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    research_job_id: Mapped[uuid.UUID] = mapped_column()
    processing_job_id: Mapped[uuid.UUID] = mapped_column()
    configuration_record_id: Mapped[uuid.UUID] = mapped_column()
    configuration_execution_digest: Mapped[str] = mapped_column(String(64))
    cutoff: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content_digest: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)


class SecEvidencePacket(Base, CreatedAtMixin):
    """One immutable completed Question Set run for a ResearchJob."""

    __tablename__ = "sec_evidence_packets"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "research_job_id",
            "content_digest",
            name="uq_sec_packet_assessment_identity",
        ),
        UniqueConstraint(
            "research_job_id",
            "question_set_id",
            "question_set_version",
            "retrieval_policy_id",
            "retrieval_policy_version",
            "rrf_k",
            name="uq_sec_evidence_packet_identity",
        ),
        CheckConstraint("rrf_k >= 0", name="ck_sec_packet_rrf_k"),
        ForeignKeyConstraint(
            ["retrieval_scope_id", "research_job_id"],
            ["sec_retrieval_scopes.id", "sec_retrieval_scopes.research_job_id"],
            name="fk_sec_packet_retrieval_scope",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "id", "processing_job_id", name="uq_sec_packet_processing_job"
        ),
        CheckConstraint(
            "processing_job_status = 'completed'", name="ck_sec_packet_completed_job"
        ),
        CheckConstraint(
            "(configuration_record_id IS NULL AND configuration_execution_digest IS NULL) OR "
            "(configuration_record_id IS NOT NULL AND configuration_execution_digest IS NOT NULL)",
            name="ck_sec_packet_configuration_identity",
        ),
        ForeignKeyConstraint(
            ["research_job_id", "configuration_record_id"],
            ["research_job.id", "research_job.sec_retrieval_configuration_id"],
            name="fk_sec_packet_job_configuration",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["configuration_record_id", "configuration_execution_digest"],
            [
                "sec_retrieval_configurations.id",
                "sec_retrieval_configurations.execution_digest",
            ],
            name="fk_sec_packet_configuration_digest",
            ondelete="RESTRICT",
        ),
        constraints.sec_packet_authoritative_job_constraint(),
        constraints.sec_packet_completed_job_constraint(),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    research_job_id: Mapped[uuid.UUID] = mapped_column(index=True)
    processing_job_id: Mapped[uuid.UUID] = mapped_column()
    processing_job_status: Mapped[str] = mapped_column(String(9), default="completed")
    question_set_id: Mapped[str] = mapped_column(String)
    question_set_version: Mapped[str] = mapped_column(String)
    retrieval_policy_id: Mapped[str] = mapped_column(
        String, default="rrf", server_default="rrf"
    )
    retrieval_policy_version: Mapped[str] = mapped_column(
        String, default="v1", server_default="v1"
    )
    rrf_k: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    content_digest: Mapped[str] = mapped_column(String(64))
    question_set_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    configuration_record_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    configuration_execution_digest: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    retrieval_scope_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    configuration: Mapped[SecRetrievalConfiguration | None] = relationship(
        foreign_keys=[configuration_record_id, configuration_execution_digest]
    )

    queries: Mapped[list["SecEvidencePacketQuery"]] = relationship(
        back_populates="packet",
        cascade="all, delete-orphan",
        order_by="SecEvidencePacketQuery.position",
    )


class SecEvidencePacketQuery(Base):
    """One successful fixed-query method, ordered by query then search method."""

    __tablename__ = "sec_evidence_packet_queries"
    __table_args__ = (
        UniqueConstraint("packet_id", "position", name="uq_sec_packet_query_position"),
        UniqueConstraint(
            "packet_id", "query_id", "search_method", name="uq_sec_packet_query_id"
        ),
        UniqueConstraint("id", "packet_id", name="uq_sec_packet_query_packet"),
        CheckConstraint("position >= 0", name="ck_sec_packet_query_position"),
        CheckConstraint("outcome = 'succeeded'", name="ck_sec_packet_query_success"),
        CheckConstraint(
            "search_method IN ('semantic', 'keyword')",
            name="ck_sec_packet_query_method",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    packet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sec_evidence_packets.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(Integer)
    question_id: Mapped[str] = mapped_column(String)
    query_id: Mapped[str] = mapped_column(String)
    search_method: Mapped[str] = mapped_column(
        String(8), default="semantic", server_default="semantic"
    )
    query_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    outcome: Mapped[str] = mapped_column(String(9), default="succeeded")

    packet: Mapped[SecEvidencePacket] = relationship(back_populates="queries")
    citations: Mapped[list["SecEvidencePacketCitation"]] = relationship(
        back_populates="query",
        cascade="all, delete-orphan",
        order_by="SecEvidencePacketCitation.rank",
    )


class SecEvidencePacketCitation(Base):
    """Ranked retrieval snapshot with database-enforced Selected Filing Set links."""

    __tablename__ = "sec_evidence_packet_citations"
    __table_args__ = (
        UniqueConstraint("query_id", "rank", name="uq_sec_packet_citation_rank"),
        CheckConstraint("rank >= 0", name="ck_sec_packet_citation_rank"),
        constraints.sec_citation_packet_query_constraint(),
        constraints.sec_citation_packet_job_constraint(),
        constraints.sec_citation_selected_document_constraint(),
        constraints.sec_citation_operation_document_constraint(),
        constraints.sec_citation_chunk_operation_constraint(),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    query_id: Mapped[int] = mapped_column(Integer)
    packet_id: Mapped[uuid.UUID] = mapped_column()
    processing_job_id: Mapped[uuid.UUID] = mapped_column()
    filing_document_id: Mapped[int] = mapped_column(Integer)
    chunking_operation_id: Mapped[uuid.UUID] = mapped_column()
    chunk_id: Mapped[str] = mapped_column(String)
    rank: Mapped[int] = mapped_column(Integer)
    citation_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)

    query: Mapped[SecEvidencePacketQuery] = relationship(back_populates="citations")
