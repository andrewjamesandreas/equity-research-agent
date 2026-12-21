"""Span ID proposals, registered answer forms, resolution, and saved-result checks."""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from pydantic import JsonValue

from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.contracts import (
    CitedPassage,
    EvidenceConflict,
    EvidenceFinding,
    LocallyCitedProposal,
    ProposedSpanPassage,
    ProposedSpanQuestionAssessment,
    QuestionAssessment,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
    SelectedEvidenceSource,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    FrozenSpan,
    FrozenSpanManifest,
    PreparedCitationInput,
    SpanManifestPreparationError,
    recover_span_input,
    verify_span_manifest,
)

if TYPE_CHECKING:
    from app.services.research_jobs.question_assessment.execution_records import (
        SuccessfulQuestionExecution,
    )

_ANSWER_FORM_DIRECTORY = Path(__file__).with_name("answer_forms")


@dataclass(frozen=True)
class AnswerForm:
    """One registered answer-form version: the schema sent and the reply parser.

    ``tool_description`` replaces the output tool's description when set, so a
    version keeps the description its original runs received.
    """

    schema_file: str
    parser: type[ProposedSpanQuestionAssessment]
    tool_description: str | None = None

    @property
    def schema(self) -> dict[str, JsonValue]:
        """Return a new copy of the committed JSON schema the model receives."""
        return json.loads(_committed_schema_text(self.schema_file))


@cache
def _committed_schema_text(schema_file: str) -> str:
    return (_ANSWER_FORM_DIRECTORY / schema_file).read_text(encoding="utf-8")


# The version new batches pin.
SPAN_SCHEMA_VERSION = "span-assessment/v2"
SPAN_VALIDATOR_VERSION = "span-map/v1"
# A saved batch runs and reads with the form registered for its schema version.
# Retire a version by removing it. A new version needs its own committed file.
ANSWER_FORMS: Mapping[str, AnswerForm] = MappingProxyType(
    {
        "span-assessment/v1": AnswerForm(
            "span-assessment-v1.json",
            ProposedSpanQuestionAssessment,
            tool_description=(
                "Assessment with ID-only citations and shared judgment semantics."
            ),
        ),
        SPAN_SCHEMA_VERSION: AnswerForm(
            "span-assessment-v2.json", ProposedSpanQuestionAssessment
        ),
    }
)
SPAN_ASSESSMENT_VERSIONS = frozenset(
    (schema_version, SPAN_VALIDATOR_VERSION) for schema_version in ANSWER_FORMS
)
# Recovery, publication and memo reads accept saved assessments of these
# (schema, validator) versions: cited span assessments and model-free results.
SUPPORTED_ASSESSMENT_VERSIONS = SPAN_ASSESSMENT_VERSIONS | {
    ("empty-evidence/v1", "empty-evidence/v1")
}


@dataclass(frozen=True)
class ResolvedCitation:
    """One verified local reference and range in its original source."""

    passage_ref: str
    evidence_ref: str
    exact_excerpt: str
    start_offset: int
    end_offset: int
    source: SelectedEvidenceSource


class CitationValidationError(ValueError):
    """A rejected citation with its stable correction issue code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def answer_form(configuration: AssessmentConfiguration) -> AnswerForm:
    """Return the registered answer form that a batch's configuration pins.

    Call this before any model call and when reading saved results. The model
    receives exactly this form, and its parser checks every reply.

    Raises:
        ValueError: The schema or validator version is not registered, or the
            saved output schema differs from the registered form.
    """
    form = ANSWER_FORMS.get(configuration.schema_version)
    if form is None or configuration.validator_version != SPAN_VALIDATOR_VERSION:
        raise ValueError("Citation policy has unsupported schema or validator version")
    if configuration.output_schema != form.schema:
        raise ValueError("Saved output schema differs from its registered answer form")
    return form


def resolve_question_assessment(
    *,
    question_input: QuestionAssessmentInput,
    proposal: ProposedSpanQuestionAssessment,
    prepared: PreparedCitationInput,
) -> QuestionAssessment:
    """Verify citations and assign durable identities without I/O.

    Raises:
        CitationValidationError: A selected span or the frozen input is invalid.
    """
    # Revalidate snapshots rather than trusting model_copy/model_construct bypasses.
    question_input = QuestionAssessmentInput.model_validate(question_input.model_dump())
    proposal = ProposedSpanQuestionAssessment.model_validate(proposal.model_dump())
    resolved = resolve_span_citations(prepared, question_input, proposal)
    return build_question_assessment(question_input, proposal, resolved)


def build_question_assessment(
    question_input: QuestionAssessmentInput,
    proposal: LocallyCitedProposal,
    resolved: Iterable[ResolvedCitation],
) -> QuestionAssessment:
    """Construct one canonical result from verified source ranges and local links."""
    assessment_id = uuid4()
    passages = []
    passage_ids: dict[str, list[UUID]] = {}
    range_ids = {}
    for item in resolved:
        key = _range_key(item)
        passage_id = range_ids.get(key)
        if passage_id is not None:
            refs = passage_ids.setdefault(item.passage_ref, [])
            if passage_id not in refs:
                refs.append(passage_id)
            continue
        passage_id = uuid4()
        range_ids[key] = passage_id
        passage_ids.setdefault(item.passage_ref, []).append(passage_id)
        passages.append(
            CitedPassage(
                passage_id=passage_id,
                assessment_id=assessment_id,
                packet_id=question_input.context.packet_id,
                evidence_ref=item.evidence_ref,
                exact_excerpt=item.exact_excerpt,
                start_offset=item.start_offset,
                end_offset=item.end_offset,
                source=item.source,
            )
        )
    findings = tuple(
        EvidenceFinding(
            finding_id=uuid4(),
            assessment_id=assessment_id,
            statement=item.statement,
            passage_ids=tuple(
                dict.fromkeys(
                    pid for ref in item.passage_refs for pid in passage_ids[ref]
                )
            ),
        )
        for item in proposal.findings
    )
    conflicts = tuple(
        EvidenceConflict(
            description=item.description,
            passage_ids=tuple(
                dict.fromkeys(
                    pid for ref in item.passage_refs for pid in passage_ids[ref]
                )
            ),
            resolved=item.resolved,
            explanation=item.explanation,
        )
        for item in proposal.conflicts
    )
    return QuestionAssessment(
        assessment_id=assessment_id,
        context=question_input.context,
        question=question_input.question,
        input_digest=question_input.content_digest,
        findings=findings,
        passages=tuple(passages),
        conflicts=conflicts,
        **proposal.model_dump(exclude={"findings", "passages", "conflicts"}),
    )


def _range_key(item: ResolvedCitation | CitedPassage) -> tuple[str, UUID, int, int]:
    """Identify an exact source range, independent of its passage identity."""
    return (
        item.source.chunk_id,
        item.source.operation_id,
        item.start_offset,
        item.end_offset,
    )


def local_passage_mapping(
    *,
    question_input: QuestionAssessmentInput,
    proposal: ProposedSpanQuestionAssessment,
    assessment: QuestionAssessment,
    prepared: PreparedCitationInput,
) -> dict[str, tuple[str, ...]]:
    """Map model-local references to distinct canonical identities by exact range."""
    by_range = {_range_key(item): str(item.passage_id) for item in assessment.passages}
    mapping: dict[str, list[str]] = {}
    for item in resolve_span_citations(prepared, question_input, proposal):
        key = _range_key(item)
        if key not in by_range:
            raise ValueError("Resolved passage is absent from canonical result")
        ids = mapping.setdefault(item.passage_ref, [])
        if by_range[key] not in ids:
            ids.append(by_range[key])
    return {key: tuple(value) for key, value in mapping.items()}


def canonical_assessment_content(assessment: QuestionAssessment) -> dict[str, object]:
    """Compare canonical results without their generated assessment identities."""
    passage_positions = {
        item.passage_id: index for index, item in enumerate(assessment.passages)
    }
    return {
        **assessment.model_dump(
            mode="json",
            exclude={
                "assessment_id",
                "context",
                "question",
                "input_digest",
                "findings",
                "passages",
                "conflicts",
            },
        ),
        "passages": [
            item.model_dump(mode="json", exclude={"passage_id", "assessment_id"})
            for item in assessment.passages
        ],
        "findings": [
            {
                **item.model_dump(
                    mode="json", exclude={"finding_id", "assessment_id", "passage_ids"}
                ),
                "passage_positions": tuple(
                    passage_positions[passage_id] for passage_id in item.passage_ids
                ),
            }
            for item in assessment.findings
        ],
        "conflicts": [
            {
                **item.model_dump(mode="json", exclude={"passage_ids"}),
                "passage_positions": tuple(
                    passage_positions[passage_id] for passage_id in item.passage_ids
                ),
            }
            for item in assessment.conflicts
        ],
    }


def validate_cited_assessment(
    *,
    question_input: QuestionAssessmentInput,
    assessment: QuestionAssessment,
    proposal: ProposedSpanQuestionAssessment,
    expected_context: ResearchJobContext,
    configuration: AssessmentConfiguration,
    prepared_citation: dict[str, JsonValue] | None,
    passage_ref_mapping: dict[str, tuple[str, ...]] | None,
) -> None:
    """Require the exact pinned input, source snapshots, ranges and proposal content.

    Ownership and database relationship checks remain the repository's responsibility.

    Args:
        question_input: Authoritative input recovered through the owned repository.
        assessment: Submitted or recovered application-identified result.
        proposal: Accepted proposal retained in the successful call audit.
        expected_context: Original input context on submission, execution context on recovery.
        configuration: The batch's pinned assessment configuration.
        prepared_citation: Saved span input the proposal was resolved against.
        passage_ref_mapping: Saved model-local to canonical passage mapping.

    Raises:
        ValueError: The result differs from its pinned input or proposal.
    """
    if (
        assessment.context != expected_context
        or assessment.question != question_input.question
        or assessment.input_digest != question_input.content_digest
    ):
        raise ValueError("Assessment differs from the owned question input")
    sources = {item.evidence_ref: item.source for item in question_input.evidence}
    if any(
        sources.get(item.evidence_ref) != item.source for item in assessment.passages
    ):
        raise ValueError("Assessment citation differs from authoritative evidence")
    answer_form(configuration)
    if prepared_citation is None or passage_ref_mapping is None:
        raise ValueError("Saved span input or passage mapping is missing")
    prepared = recover_span_input(prepared_citation, question_input)
    resolved = resolve_question_assessment(
        question_input=question_input,
        proposal=proposal,
        prepared=prepared,
    )
    if canonical_assessment_content(assessment) != canonical_assessment_content(
        resolved
    ):
        raise ValueError("Assessment differs from its accepted proposal")
    if passage_ref_mapping != local_passage_mapping(
        question_input=question_input,
        proposal=proposal,
        assessment=assessment,
        prepared=prepared,
    ):
        raise ValueError("Saved passage mapping differs from the accepted proposal")


def validate_cited_publication(
    *,
    question_input: QuestionAssessmentInput,
    configuration: AssessmentConfiguration,
    assessment: QuestionAssessment,
    audit: "SuccessfulQuestionExecution",
) -> None:
    """Require a cited result and audit that the claimed input and pins permit.

    Args:
        question_input: The claimed question's authoritative input.
        configuration: The batch's pinned assessment configuration.
        assessment: Resolved result carrying its original input context.
        audit: Accepted proposal and successful call evidence.

    Raises:
        ValueError: The evidence is empty, the audit's configuration differs from
            the pinned one, or the result fails cited-assessment validation.
    """
    if not question_input.evidence:
        raise ValueError("Empty evidence requires deterministic completion")
    if audit.configuration_digest != configuration.content_digest:
        raise ValueError("Execution configuration differs from the pinned batch")
    validate_cited_assessment(
        question_input=question_input,
        assessment=assessment,
        proposal=audit.proposal,
        expected_context=question_input.context,
        configuration=configuration,
        prepared_citation=audit.prepared_citation,
        passage_ref_mapping=audit.passage_ref_mapping,
    )


def resolve_span_citations(
    prepared: PreparedCitationInput,
    question_input: QuestionAssessmentInput,
    proposal: ProposedSpanQuestionAssessment,
) -> tuple[ResolvedCitation, ...]:
    """Return exact original slices through the verified frozen span manifest.

    Raises:
        CitationValidationError: The first invalid input or span selection.
    """
    try:
        verify_span_manifest(prepared.manifest, question_input)
    except SpanManifestPreparationError as exc:
        raise CitationValidationError(exc.code, str(exc)) from exc
    if prepared.source_snapshot_digest != question_input.content_digest:
        raise CitationValidationError(
            "source_changed", "Prepared source snapshot differs from input"
        )
    sources = _verified_span_sources(question_input)
    spans = {item.span_id: item for item in prepared.manifest.spans}
    return tuple(
        citation
        for passage in proposal.passages
        for citation in _resolve_passage(passage, sources, spans)
    )


def _verified_span_sources(
    question_input: QuestionAssessmentInput,
) -> dict[str, SelectedEvidenceSource]:
    """Check selected evidence identities and scope before any span lookup."""
    sources = {item.evidence_ref: item.source for item in question_input.evidence}
    identities = {(source.chunk_id, source.operation_id) for source in sources.values()}
    if len(sources) != len(question_input.evidence) or len(identities) != len(sources):
        raise CitationValidationError(
            "duplicate_source", "Selected evidence has duplicate source identities"
        )
    if any(
        source.document_id not in question_input.permitted_document_ids
        or source.chunking_policy != question_input.chunking_policy
        for source in sources.values()
    ):
        raise CitationValidationError(
            "source_out_of_scope",
            "Selected evidence differs from permitted document scope or chunking policy",
        )
    return sources


def _resolve_passage(
    passage: ProposedSpanPassage,
    sources: Mapping[str, SelectedEvidenceSource],
    spans: Mapping[str, FrozenSpan],
) -> list[ResolvedCitation]:
    """Resolve each selected span in order, rejecting the first invalid choice."""
    source = sources.get(passage.evidence_ref)
    if source is None:
        raise CitationValidationError(
            "unknown_evidence",
            f"Passage {passage.passage_ref} must reference supplied evidence",
        )
    citations: list[ResolvedCitation] = []
    for span_id in passage.span_ids:
        span = spans.get(span_id)
        if span is None:
            raise CitationValidationError(
                "unknown_span",
                f"Passage {passage.passage_ref} selects unknown span {span_id}",
            )
        if span.evidence_ref != passage.evidence_ref:
            raise CitationValidationError(
                "foreign_span", f"Span {span_id} belongs to another evidence reference"
            )
        if not span.selectable:
            raise CitationValidationError(
                "non_selectable_span", f"Span {span_id} is not selectable"
            )
        citations.append(
            ResolvedCitation(
                passage_ref=passage.passage_ref,
                evidence_ref=passage.evidence_ref,
                exact_excerpt=span.text,
                start_offset=span.start_offset,
                end_offset=span.end_offset,
                source=source,
            )
        )
    return citations


def selected_span_excerpts(
    question_input: QuestionAssessmentInput,
    prepared_citation: dict[str, JsonValue] | None,
    passages: tuple[CitedPassage, ...],
    groups: Mapping[str, Sequence[str]],
) -> dict[str, CitedPassage]:
    """Resolve selected manifest spans by verified source and Unicode range in filing order."""
    if prepared_citation is None:
        raise ValueError("Missing saved span input")
    manifest = recover_span_input(prepared_citation, question_input).manifest
    if not isinstance(manifest, FrozenSpanManifest):
        raise ValueError("Missing frozen span manifest")
    # Evidence refs are unique within this verified manifest and identify its source.
    by_range = {(p.evidence_ref, p.start_offset, p.end_offset): p for p in passages}
    if len(by_range) != len(passages):
        raise ValueError("Ambiguous saved passage range")
    selected = {span_id for group in groups.values() for span_id in group}
    sources = {e.evidence_ref: e.source for e in question_input.evidence}
    resolved: dict[str, CitedPassage] = {}
    for span in manifest.spans:
        if span.span_id not in selected:
            continue
        passage = by_range.get((span.evidence_ref, span.start_offset, span.end_offset))
        if (
            passage is None
            or not span.selectable
            or passage.source != sources.get(span.evidence_ref)
            or passage.exact_excerpt != span.text
        ):
            raise ValueError("Selected span differs from its permitted source passage")
        resolved[span.span_id] = passage
    if (
        set(resolved) != selected
        or len(resolved) != len(passages)
        or {p.passage_id for p in resolved.values()} != {p.passage_id for p in passages}
    ):
        raise ValueError("Missing or ambiguous selected span mapping")
    return resolved
