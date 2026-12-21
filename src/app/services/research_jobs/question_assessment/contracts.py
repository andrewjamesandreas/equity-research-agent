"""Shared judgment rules, span proposals, canonical and model-free assessments, and sets."""

from collections.abc import Iterable, Sequence
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.contract_types import NonBlankText
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
    SelectedEvidenceSource,
)
from app.services.research_jobs.sec_evidence import questions


AssessmentStatus = Literal[
    "answered", "partial", "insufficient_evidence", "conflicting_evidence"
]


def _without_docstrings(schema: dict[str, Any]) -> None:
    """Drop the class docstring Pydantic copies into each model's JSON schema.

    The provider output schema is pinned with every batch, so prose meant for
    contributors must not reach it. State guidance for the model in the
    versioned instructions instead.
    """
    schema.pop("description", None)


class _AssessmentModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_extra=_without_docstrings
    )


def _require_unique(values: Iterable[str | UUID], label: str) -> None:
    identities = tuple(values)
    if len(identities) != len(set(identities)):
        raise ValueError(f"Duplicate {label}")


def _validate_passage_references[Reference](
    available: set[Reference], groups: Iterable[tuple[Reference, ...]]
) -> None:
    used: set[Reference] = set()
    for references in groups:
        if len(references) != len(set(references)):
            raise ValueError("Duplicate supporting passage references")
        if not set(references) <= available:
            raise ValueError("Dangling supporting passage references")
        used.update(references)
    if used != available:
        raise ValueError("Orphan passages have no finding or conflict reference")


def _validate_judgment(
    *,
    status: AssessmentStatus,
    answer: str | None,
    has_findings: bool,
    missing_information: tuple[str, ...],
    unresolved_conflicts: bool,
) -> None:
    if unresolved_conflicts != (status == "conflicting_evidence"):
        raise ValueError(
            "Unresolved material conflicts require conflicting_evidence status"
        )
    if status == "answered" and missing_information:
        raise ValueError("answered assessments cannot report material gaps")
    if status in {"answered", "partial"} and (answer is None or not has_findings):
        raise ValueError(f"{status} assessments require an answer and cited findings")
    if status == "partial" and not missing_information:
        raise ValueError(
            "partial assessments must identify material missing information"
        )
    if status == "insufficient_evidence" and answer is not None:
        raise ValueError(
            "insufficient_evidence assessments cannot claim a supported answer"
        )


class ProposedFinding(_AssessmentModel):
    """One factual statement with local supporting passage references."""

    finding_ref: NonBlankText
    statement: NonBlankText
    passage_refs: tuple[NonBlankText, ...] = Field(min_length=1)


class ProposedConflict(_AssessmentModel):
    """Material contradiction and the agent's judgment of its resolution."""

    description: NonBlankText
    passage_refs: tuple[NonBlankText, ...] = Field(min_length=2)
    resolved: bool = Field(strict=True)
    explanation: NonBlankText


class AssessmentJudgment(_AssessmentModel):
    """Shared judgment content, without independently proving completeness."""

    status: AssessmentStatus
    answer: NonBlankText | None
    assessment_rationale: NonBlankText
    missing_information: tuple[NonBlankText, ...]
    limitations: tuple[NonBlankText, ...]


class LocalPassage(Protocol):
    """A proposed passage identified by its question-local reference."""

    @property
    def passage_ref(self) -> str: ...


class LocallyCitedProposal(Protocol):
    """Judgment fields and local passage links of a span or evaluation proposal."""

    @property
    def status(self) -> AssessmentStatus: ...

    @property
    def answer(self) -> str | None: ...

    @property
    def missing_information(self) -> tuple[str, ...]: ...

    @property
    def findings(self) -> tuple[ProposedFinding, ...]: ...

    @property
    def passages(self) -> Sequence[LocalPassage]: ...

    @property
    def conflicts(self) -> tuple[ProposedConflict, ...]: ...

    def model_dump(self, *, exclude: set[str]) -> dict[str, Any]: ...


def validate_local_citations(proposal: LocallyCitedProposal) -> None:
    """Check a proposal's judgment and its question-local passage references.

    Raises:
        ValueError: The judgment is inconsistent, or a local reference is
            duplicated, dangling or unused.
    """
    _validate_judgment(
        status=proposal.status,
        answer=proposal.answer,
        has_findings=bool(proposal.findings),
        missing_information=proposal.missing_information,
        unresolved_conflicts=any(not item.resolved for item in proposal.conflicts),
    )
    passage_refs = tuple(item.passage_ref for item in proposal.passages)
    finding_refs = tuple(item.finding_ref for item in proposal.findings)
    _require_unique((*passage_refs, *finding_refs), "local identities")
    _validate_passage_references(
        set(passage_refs),
        (item.passage_refs for item in (*proposal.findings, *proposal.conflicts)),
    )


class ProposedSpanPassage(_AssessmentModel):
    """One local passage selection; source ranges are supplied by the manifest."""

    passage_ref: NonBlankText
    evidence_ref: NonBlankText
    span_ids: tuple[NonBlankText, ...] = Field(min_length=1)


class ProposedSpanQuestionAssessment(AssessmentJudgment):
    """Assessment with ID-only citations and shared judgment semantics."""

    findings: tuple[ProposedFinding, ...]
    passages: tuple[ProposedSpanPassage, ...]
    conflicts: tuple[ProposedConflict, ...]

    @model_validator(mode="after")
    def validate_structure(self) -> "ProposedSpanQuestionAssessment":
        validate_local_citations(self)
        return self


class CitedPassage(_AssessmentModel):
    """One verified half-open range in one stored chunk, with source provenance."""

    passage_id: UUID
    assessment_id: UUID
    packet_id: UUID
    evidence_ref: NonBlankText
    exact_excerpt: NonBlankText
    start_offset: int = Field(ge=0, strict=True)
    end_offset: int = Field(gt=0, strict=True)
    coordinate_space: Literal["stored_chunk_text_unicode_code_points"] = (
        "stored_chunk_text_unicode_code_points"
    )
    source: SelectedEvidenceSource

    @model_validator(mode="after")
    def validate_range(self) -> "CitedPassage":
        if not 0 <= self.start_offset < self.end_offset <= len(self.source.content):
            raise ValueError(
                "Passage range must be nonempty and within stored chunk text"
            )
        if (
            self.source.content[self.start_offset : self.end_offset]
            != self.exact_excerpt
        ):
            raise ValueError("Passage range does not match its exact quotation")
        return self


class EvidenceFinding(_AssessmentModel):
    """Application-identified factual finding linked to its cited passages."""

    finding_id: UUID
    assessment_id: UUID
    statement: NonBlankText
    passage_ids: tuple[UUID, ...] = Field(min_length=1)


class EvidenceConflict(_AssessmentModel):
    """A preserved contradiction referencing application-identified passages."""

    description: NonBlankText
    passage_ids: tuple[UUID, ...] = Field(min_length=2)
    resolved: bool = Field(strict=True)
    explanation: NonBlankText


class QuestionAssessment(AssessmentJudgment):
    """Resolved assessment retaining the pinned basis of the agent's judgment."""

    assessment_id: UUID
    context: ResearchJobContext
    question: questions.EvidenceQuestion
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    findings: tuple[EvidenceFinding, ...]
    passages: tuple[CitedPassage, ...]
    conflicts: tuple[EvidenceConflict, ...]

    @model_validator(mode="after")
    def validate_structure(self) -> "QuestionAssessment":
        _validate_judgment(
            status=self.status,
            answer=self.answer,
            has_findings=bool(self.findings),
            missing_information=self.missing_information,
            unresolved_conflicts=any(not item.resolved for item in self.conflicts),
        )
        passage_ids = tuple(item.passage_id for item in self.passages)
        finding_ids = tuple(item.finding_id for item in self.findings)
        _require_unique(
            (self.assessment_id, *passage_ids, *finding_ids), "durable identities"
        )
        for passage in self.passages:
            if (passage.assessment_id, passage.packet_id) != (
                self.assessment_id,
                self.context.packet_id,
            ):
                raise ValueError("Passage belongs to another assessment or packet")
        if any(item.assessment_id != self.assessment_id for item in self.findings):
            raise ValueError("Finding belongs to another assessment")
        _validate_passage_references(
            set(passage_ids),
            (item.passage_ids for item in (*self.findings, *self.conflicts)),
        )
        return self


class EmptyEvidenceAssessment(_AssessmentModel):
    """An assessment with no supported answer, findings or cited passages."""

    status: Literal["insufficient_evidence"] = "insufficient_evidence"
    answer: None = None
    findings: tuple[()] = ()
    passages: tuple[()] = ()
    assessment_rationale: NonBlankText
    missing_information: tuple[NonBlankText, ...] = Field(min_length=1)
    conflicts: tuple[()] = ()
    limitations: tuple[NonBlankText, ...] = ()


def assess_empty_evidence(
    question_input: QuestionAssessmentInput,
) -> EmptyEvidenceAssessment:
    """Explain the missing evidence using the pinned question and guidance.

    Raises:
        ValueError: Any selected evidence is present.
    """
    if question_input.evidence:
        raise ValueError("Deterministic assessment requires empty selected evidence")
    question = question_input.question
    gap = f"No selected evidence addresses: {question.research_question}"
    if question.answer_guidance:
        gap += f" Answer guidance: {question.answer_guidance}"
    return EmptyEvidenceAssessment(
        assessment_rationale=(
            "No selected SEC filing evidence was supplied for this question; "
            "the fixed retrieval queries are search context and cannot support an answer."
        ),
        missing_information=(gap,),
        limitations=(
            "This assessment is limited to the packet's pinned scope and selected evidence.",
        ),
    )


class AssessmentSetReference(BaseModel):
    """Identity needed to open a published assessment set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    context: ResearchJobContext


class CompleteAssessmentSet(AssessmentSetReference):
    """Published manifest and validated assessments in pinned Question Set order."""

    question_set_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    configuration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    assessments: tuple[QuestionAssessment, ...] = Field(min_length=1)
