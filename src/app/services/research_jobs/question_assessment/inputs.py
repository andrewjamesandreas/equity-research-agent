"""Immutable assessment inputs, independent of agent and model state."""

from __future__ import annotations

from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.contract_types import NonBlankText, canonical_content_digest
from app.services.documents.regulatory_filings import policies
from app.services.research_jobs.sec_evidence import questions, retrieval


class _InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResearchJobContext(_InputModel):
    """Application identities recovered from owned records, never model assigned.

    Batch and execution identities stay absent until durable assessment records
    exist. An executor must verify those relationships before attaching them.
    """

    research_job_id: UUID
    owner_user_id: UUID
    ticker: NonBlankText
    packet_id: UUID
    assessment_batch_id: UUID | None = None
    question_execution_id: UUID | None = None
    attempt_id: UUID | None = None


class SelectedEvidenceSource(_InputModel):
    """Detached stored chunk and SEC Filing Document provenance.

    Offsets use Unicode code points in the section identified by section_path.
    Reporting period comes from submission metadata, never from filing_date or
    the historical chunk metadata field named filing_report_date.
    """

    chunk_id: NonBlankText
    operation_id: UUID
    content: NonBlankText
    chunk_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    document_id: int = Field(gt=0)
    document_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_url: NonBlankText
    cik: str = Field(pattern=r"^[0-9]{10}$")
    accession_number: str = Field(pattern=r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
    document_name: NonBlankText
    form_type: NonBlankText
    filing_date: date
    reporting_period: date | None = None
    filing_section: policies.FilingSection
    section_path: NonBlankText
    section_heading: str | None
    source_anchor: str | None
    part: str | None
    item: str | None
    document_pages: tuple[int, ...]
    start_offset: int = Field(ge=0)
    end_offset: int = Field(gt=0)
    chunk_index: int = Field(ge=0)
    chunking_policy: policies.ChunkingPolicy
    coordinate_space: Literal["section_text_unicode_code_points"] = (
        "section_text_unicode_code_points"
    )

    @model_validator(mode="after")
    def verify_content(self) -> "SelectedEvidenceSource":
        if (
            sha256(self.content.encode("utf-8")).hexdigest()
            != self.chunk_content_sha256
        ):
            raise ValueError("Stored chunk text differs from its checksum")
        if self.end_offset - self.start_offset != len(self.content):
            raise ValueError("Stored chunk offsets differ from its text length")
        return self


class QuestionEvidence(_InputModel):
    """One selected source with a question-local evidence reference."""

    evidence_ref: NonBlankText
    source: SelectedEvidenceSource
    rrf_score: float = Field(gt=0, allow_inf_nan=False)


class QuestionAssessmentInput(_InputModel):
    """Complete model-visible input; fixed queries are context, not evidence."""

    context: ResearchJobContext
    question: questions.EvidenceQuestion
    question_set_id: NonBlankText
    question_set_version: NonBlankText
    question_set_digest: str
    processing_job_id: UUID
    configuration_record_id: UUID
    configuration_execution_digest: str
    retrieval_scope_id: UUID | None
    permitted_document_ids: tuple[int, ...]
    chunking_policy: policies.ChunkingPolicy
    selection_k: int = Field(gt=0)
    evidence: tuple[QuestionEvidence, ...]
    content_digest: str = ""

    @model_validator(mode="after")
    def verify_digest(self) -> "QuestionAssessmentInput":
        digest = canonical_content_digest(self)
        if self.content_digest and self.content_digest != digest:
            raise ValueError("Assessment input digest does not match its content")
        object.__setattr__(self, "content_digest", digest)
        return self


def assemble_question_input(
    *,
    context: ResearchJobContext,
    packet: retrieval.PublishedEvidencePacket,
    question_id: str,
    sources: tuple[SelectedEvidenceSource, ...],
    permitted_document_ids: tuple[int, ...],
    chunking_policy: policies.ChunkingPolicy,
) -> QuestionAssessmentInput:
    """Assemble verified selected evidence without retrieval or reselection.

    The caller recovers ownership, context and permitted scope from authoritative
    records. This boundary verifies packet relationships and every selected
    citation against the batched stored sources. No full method outcome enters
    the returned model input; queries remain part of the pinned question context.

    Raises:
        ValueError: Packet, scope, source text, policy or provenance disagree.
    """
    configuration_record_id, configuration_execution_digest = (
        _require_configured_packet(context, packet)
    )
    question = _pinned_question(packet, question_id)
    evidence = _question_evidence(
        packet,
        question_id,
        sources,
        permitted_document_ids=permitted_document_ids,
        chunking_policy=chunking_policy,
    )
    return QuestionAssessmentInput(
        context=context,
        question=question,
        question_set_id=packet.question_set.set_id,
        question_set_version=packet.question_set.version,
        question_set_digest=packet.question_set.content_digest,
        processing_job_id=packet.processing_job_id,
        configuration_record_id=configuration_record_id,
        configuration_execution_digest=configuration_execution_digest,
        retrieval_scope_id=packet.retrieval_scope_id,
        permitted_document_ids=tuple(sorted(set(permitted_document_ids))),
        chunking_policy=chunking_policy,
        selection_k=packet.evidence_selection.k if packet.evidence_selection else 0,
        evidence=evidence,
    )


_CITATION_FIELDS = (
    "content",
    "document_id",
    "document_sha256",
    "source_url",
    "cik",
    "accession_number",
    "document_name",
    "form_type",
    "filing_date",
    "filing_section",
    "section_path",
    "section_heading",
    "source_anchor",
    "start_offset",
    "end_offset",
    "chunk_index",
)


def _require_configured_packet(
    context: ResearchJobContext, packet: retrieval.PublishedEvidencePacket
) -> tuple[UUID, str]:
    """Return the packet's pinned configuration, or raise if it is foreign or unconfigured."""
    if (packet.id, packet.research_job_id) != (
        context.packet_id,
        context.research_job_id,
    ):
        raise ValueError("Packet differs from ResearchJob context")
    if (
        packet.configuration_record_id is None
        or not packet.configuration_execution_digest
    ):
        raise ValueError("Assessment requires a configured published packet")
    return packet.configuration_record_id, packet.configuration_execution_digest


def _pinned_question(
    packet: retrieval.PublishedEvidencePacket, question_id: str
) -> questions.EvidenceQuestion:
    """Return the question from the packet's Question Set, or raise if it is absent."""
    question = next(
        (
            item
            for item in packet.question_set.questions
            if item.question_id == question_id
        ),
        None,
    )
    if question is None:
        raise ValueError("Question is not in the packet's pinned Question Set")
    return question


def _question_evidence(
    packet: retrieval.PublishedEvidencePacket,
    question_id: str,
    sources: tuple[SelectedEvidenceSource, ...],
    *,
    permitted_document_ids: tuple[int, ...],
    chunking_policy: policies.ChunkingPolicy,
) -> tuple[QuestionEvidence, ...]:
    """Number the question's verified selected chunks E1... in first-occurrence order.

    Every occurrence, duplicates included, is verified before a duplicate is skipped.

    Raises:
        ValueError: Sources repeat an identity, or a selected chunk fails verification.
    """
    source_by_identity = {(item.chunk_id, item.operation_id): item for item in sources}
    if len(source_by_identity) != len(sources):
        raise ValueError("Duplicate authoritative source identities")
    evidence: list[QuestionEvidence] = []
    seen: set[tuple[str, UUID]] = set()
    for pooled in packet.selected_evidence[question_id]:
        chunk = pooled.chunk
        identity = (chunk.chunk_id, chunk.operation_id)
        source = _require_authoritative_citation(
            chunk,
            source_by_identity.get(identity),
            permitted_document_ids=permitted_document_ids,
            chunking_policy=chunking_policy,
        )
        if identity in seen:
            continue
        seen.add(identity)
        evidence.append(
            QuestionEvidence(
                evidence_ref=f"E{len(evidence) + 1}",
                source=source,
                rrf_score=pooled.rrf_score,
            )
        )
    return tuple(evidence)


def _require_authoritative_citation(
    chunk: policies.RetrievedChunk,
    source: SelectedEvidenceSource | None,
    *,
    permitted_document_ids: tuple[int, ...],
    chunking_policy: policies.ChunkingPolicy,
) -> SelectedEvidenceSource:
    """Return the stored source for a selected chunk, or raise if any citation fact differs."""
    if source is None:
        raise ValueError("Selected chunk has no authoritative source")
    if source.document_id not in permitted_document_ids:
        raise ValueError("Selected chunk is outside the permitted retrieval scope")
    if source.chunking_policy != chunking_policy:
        raise ValueError("Selected chunk policy differs from the pinned policy")
    if any(
        getattr(chunk, name) != getattr(source, name) for name in _CITATION_FIELDS
    ) or (chunk.chunking_policy_id, chunk.chunking_policy_version) != (
        chunking_policy.policy_id,
        chunking_policy.version,
    ):
        raise ValueError("Selected citation differs from authoritative stored evidence")
    return source
