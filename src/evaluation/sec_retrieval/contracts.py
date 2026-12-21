"""Versioned, immutable inputs for SEC retrieval evaluation."""

from collections.abc import Hashable
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.contract_types import NonBlankText, canonical_content_digest
from app.services.documents.regulatory_filings.policies import (
    ChunkingPolicy,
    EmbeddingPolicy,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    KeywordSearchPolicy as KeywordSearchPolicy,
    Policy as Policy,
    RetrievalPolicy as RetrievalPolicy,
    validate_embedding_revision,
)


def _unique(values: list[Hashable], label: str) -> None:
    """Reject repeated identities within one evaluation input.

    Args:
        values: Identities whose equality determines duplication.
        label: Description included in a validation error.

    Raises:
        ValueError: If an identity appears more than once.
    """
    if len(values) != len(set(values)):
        raise ValueError(f"{label} must be unique")


Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class VersionedInput(BaseModel):
    """Compute a digest using the Question Set canonical JSON convention."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    content_digest: str = ""

    @model_validator(mode="after")
    def validate_digest(self) -> Self:
        """Set the canonical digest and reject a stale supplied digest.

        Returns:
            This immutable input with its computed ``content_digest``.

        Raises:
            ValueError: If a supplied digest differs from validated content.
        """
        digest = canonical_content_digest(self)
        if self.content_digest and self.content_digest != digest:
            raise ValueError("content_digest does not match validated content")
        object.__setattr__(self, "content_digest", digest)
        return self


class DocumentIdentity(BaseModel):
    """One SEC document, pinned by its accession, name, and content hash."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    cik: NonBlankText
    accession_number: str = Field(pattern=r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
    document_name: NonBlankText
    document_sha256: Sha256


class EvaluationDocumentSet(VersionedInput):
    """Versioned manifest of the stored SEC documents an evaluation searches."""

    document_set_id: NonBlankText
    version: NonBlankText
    documents: tuple[DocumentIdentity, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_documents(self) -> Self:
        """Require each manifest document identity to occur once.

        Returns:
            This validated document set.

        Raises:
            ValueError: If CIK, accession, and document name repeat.
        """
        _unique(
            [(d.cik, d.accession_number, d.document_name) for d in self.documents],
            "document identities",
        )
        return self


class RetrievalScenario(VersionedInput):
    """Versioned set of retrieval policies to evaluate against a document set."""

    scenario_id: NonBlankText
    version: NonBlankText
    document_set_id: NonBlankText
    chunking_policy: ChunkingPolicy
    embedding_policy: EmbeddingPolicy
    query_policy: Policy
    retrieval_policy: RetrievalPolicy
    # Omitted policies preserve the canonical content of existing scenarios.
    keyword_policy: KeywordSearchPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_embedding_revision(self) -> Self:
        """Require immutable model revisions for embedding policies."""
        validate_embedding_revision(self.embedding_policy.model_revision)
        return self


class GoldenEvidenceSpan(BaseModel):
    """Half-open character range of labelled evidence within one filing section."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    document_sha256: Sha256
    section_path: NonBlankText
    start_offset: int = Field(strict=True, ge=0)
    end_offset: int = Field(strict=True, gt=0)
    text_sha256: Sha256
    note: NonBlankText | None = None

    @model_validator(mode="after")
    def validate_offsets(self) -> Self:
        """Require a nonempty half-open source span.

        Returns:
            This validated span.

        Raises:
            ValueError: If the end offset does not exceed the start offset.
        """
        if self.end_offset <= self.start_offset:
            raise ValueError("end_offset must exceed start_offset")
        return self


class GoldenEvidenceRequirement(BaseModel):
    """One piece of evidence a question needs, with its role and acceptable spans."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    requirement_id: NonBlankText
    evidence_role: str = Field(pattern=r"^(required|supporting|contextual)$")
    acceptable_spans: tuple[GoldenEvidenceSpan, ...]


class GoldenQuestion(BaseModel):
    """Labelled evidence requirements for one Question Set question."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    question_id: NonBlankText
    evidence_requirements: tuple[GoldenEvidenceRequirement, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_requirements(self) -> Self:
        """Require requirement IDs to be unique within this question.

        Returns:
            This validated golden question.

        Raises:
            ValueError: If a requirement ID repeats.
        """
        _unique(
            [r.requirement_id for r in self.evidence_requirements], "requirement IDs"
        )
        return self


class GoldenRetrievalSet(VersionedInput):
    """Versioned evidence labels for a Question Set over one document set."""

    evaluation_set_id: NonBlankText
    version: NonBlankText
    question_set_id: NonBlankText
    question_set_version: NonBlankText
    document_set_id: NonBlankText
    questions: tuple[GoldenQuestion, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_questions(self) -> Self:
        """Require question IDs to be unique within this golden set.

        Returns:
            This validated golden set.

        Raises:
            ValueError: If a question ID repeats.
        """
        _unique([q.question_id for q in self.questions], "golden question IDs")
        return self
