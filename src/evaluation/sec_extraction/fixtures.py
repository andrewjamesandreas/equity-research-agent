"""Reviewed synthetic and recorded filing inputs for offline evaluation."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.contract_types import NonBlankText
from app.services.research_jobs.question_assessment.citations import (
    ResolvedCitation,
    build_question_assessment,
)
from app.services.research_jobs.question_assessment.contracts import (
    AssessmentJudgment,
    AssessmentStatus,
    ProposedConflict,
    ProposedFinding,
    QuestionAssessment,
    validate_local_citations,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    QuestionEvidence,
    ResearchJobContext,
    SelectedEvidenceSource,
)
from app.services.documents.regulatory_filings.policies import ChunkingPolicy
from app.services.research_jobs.sec_evidence.questions import (
    EvidenceQuestion,
    FixedQuery,
    QuestionSet,
)
from app.config.strict_yaml_loader import load_yaml_mapping


# Tracked benchmark inputs: reviewed fixtures, review records, prices and envelopes.
BENCHMARKS_DIR = Path(__file__).resolve().parent / "benchmarks"

NumericOutputField = Literal["answer", "findings"]


class ReferencePassage(BaseModel):
    """An exact quotation, with an offset when it repeats in its evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passage_ref: NonBlankText
    evidence_ref: NonBlankText
    exact_excerpt: NonBlankText
    start_offset: int | None = Field(default=None, ge=0, strict=True)


class ReferenceProposal(AssessmentJudgment):
    """A reviewed reference answer that cites selected evidence by exact quotation."""

    findings: tuple[ProposedFinding, ...]
    passages: tuple[ReferencePassage, ...]
    conflicts: tuple[ProposedConflict, ...]

    @model_validator(mode="after")
    def validate_structure(self) -> "ReferenceProposal":
        validate_local_citations(self)
        return self


def resolve_reference(
    question_input: QuestionAssessmentInput, proposal: ReferenceProposal
) -> QuestionAssessment:
    """Locate each reference quotation in its evidence and build the assessment.

    Raises:
        ValueError: A quotation is absent, repeats without an offset, or cites
            evidence that was not supplied.
    """
    sources = {item.evidence_ref: item.source for item in question_input.evidence}
    passages = []
    for passage in proposal.passages:
        source = sources.get(passage.evidence_ref)
        content = source.content if source is not None else ""
        excerpt = passage.exact_excerpt
        start = passage.start_offset
        if start is None:
            start = content.find(excerpt)
            if start >= 0 and content.find(excerpt, start + 1) >= 0:
                raise ValueError(
                    f"Passage {passage.passage_ref} is ambiguous; supply start_offset"
                )
        end = start + len(excerpt)
        if source is None or start < 0 or content[start:end] != excerpt:
            raise ValueError(f"Passage {passage.passage_ref} is not an exact quotation")
        passages.append(
            ResolvedCitation(
                passage.passage_ref, passage.evidence_ref, excerpt, start, end, source
            )
        )
    return build_question_assessment(question_input, proposal, passages)


class _NumericExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    expectation_id: NonBlankText
    unit: NonBlankText
    fields: tuple[NumericOutputField, ...] = Field(min_length=1)
    equivalent_forms: tuple[NonBlankText, ...] = ()

    @model_validator(mode="after")
    def validate_fields(self) -> "_NumericExpectation":
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("Numeric expectation fields must be unique")
        if any(
            not any("0" <= char <= "9" for char in text)
            for text in self.equivalent_forms
        ):
            raise ValueError("Equivalent forms must contain a numeric token")
        return self


class ExpectedSourceAmount(_NumericExpectation):
    """A figure transcribed in the unit and period identified in the filing."""

    metric: NonBlankText
    period: NonBlankText
    value: Decimal = Field(max_digits=24, decimal_places=8)


class ExpectedDelta(_NumericExpectation):
    """A signed difference between two comparable source amounts."""

    earlier_amount_id: NonBlankText
    later_amount_id: NonBlankText


class NumericAnswerKey(BaseModel):
    """Versioned coverage labels prepared independently of the assessed answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["numeric-answer-key/v1"]
    source_amounts: tuple[ExpectedSourceAmount, ...] = ()
    derived_deltas: tuple[ExpectedDelta, ...] = ()

    @model_validator(mode="after")
    def validate_expectations(self) -> "NumericAnswerKey":
        """Require unique keys and comparable figures from distinct periods."""
        amounts = {amount.expectation_id: amount for amount in self.source_amounts}
        ids = [
            item.expectation_id for item in (*self.source_amounts, *self.derived_deltas)
        ]
        if len(set(ids)) != len(ids):
            raise ValueError("Numeric expectation IDs must be unique within a case")
        for delta in self.derived_deltas:
            earlier = amounts.get(delta.earlier_amount_id)
            later = amounts.get(delta.later_amount_id)
            if earlier is None or later is None:
                raise ValueError("Expected delta requires two labelled source amounts")
            if (
                earlier.period == later.period
                or earlier.metric != later.metric
                or earlier.unit != later.unit
            ):
                raise ValueError(
                    "Expected delta requires comparable amounts from distinct periods"
                )
        return self


class RecordedCaseSource(BaseModel):
    """Frozen public evidence, with evaluation-local application identities."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    origin: NonBlankText
    input: QuestionAssessmentInput


class ReviewedCase(BaseModel):
    """Expected behaviour stays outside the model-visible input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: NonBlankText
    question: NonBlankText
    guidance: NonBlankText | None
    review_notes: NonBlankText
    evidence: tuple[NonBlankText, ...]
    expected_status: AssessmentStatus
    required_qualifiers: tuple[NonBlankText, ...]
    material_gaps: tuple[NonBlankText, ...]
    reference_proposal: ReferenceProposal
    # Omit absent fields so historical measurement and fixture digests stay stable.
    recorded_source: RecordedCaseSource | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    numeric_answer_key: NumericAnswerKey | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    prepared_manifest_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def verify_recorded_source(self) -> "ReviewedCase":
        """Verify that the recorded question and selected evidence match the case."""
        if self.recorded_source is None:
            return self
        source = self.recorded_source.input
        if (
            source.question.research_question != self.question
            or source.question.answer_guidance != self.guidance
            or tuple(item.source.content for item in source.evidence) != self.evidence
        ):
            raise ValueError(
                "Recorded input differs from the case question or evidence"
            )
        if not source.evidence or len(source.evidence) > source.selection_k:
            raise ValueError(
                "Recorded cases require evidence within the selected cutoff"
            )
        keys = [
            (item.source.operation_id, item.source.chunk_id) for item in source.evidence
        ]
        if len(keys) != len(set(keys)):
            raise ValueError("Recorded input contains duplicate selected chunks")
        if any(
            item.source.document_id not in source.permitted_document_ids
            or item.source.chunking_policy != source.chunking_policy
            for item in source.evidence
        ):
            raise ValueError(
                "Recorded evidence differs from the document or chunking scope"
            )
        return self

    def question_input(self) -> QuestionAssessmentInput:
        """Return frozen real evidence or build explicitly synthetic sources."""
        if self.recorded_source is not None:
            return self.recorded_source.input
        policy = ChunkingPolicy(
            policy_id="extraction-fixture",
            version="v1",
            strategy="document",
            max_tokens=800,
            overlap_tokens=0,
        )
        question = EvidenceQuestion(
            question_id=self.case_id,
            category="extraction-quality",
            research_question=self.question,
            answer_guidance=self.guidance,
            queries=(
                FixedQuery(
                    question_id=self.case_id,
                    query_id=f"{self.case_id}-query",
                    query=self.question,
                    result_limit=10,
                ),
            ),
        )
        question_set = QuestionSet(
            set_id="sec-extraction-fixture",
            version="v1",
            questions=(question,),
        )
        return QuestionAssessmentInput(
            context=ResearchJobContext(
                research_job_id=UUID(int=1),
                owner_user_id=UUID(int=2),
                ticker="FIXTURE",
                packet_id=UUID(int=3),
            ),
            question=question,
            question_set_id=question_set.set_id,
            question_set_version=question_set.version,
            question_set_digest=question_set.content_digest,
            processing_job_id=UUID(int=4),
            configuration_record_id=UUID(int=5),
            configuration_execution_digest="a" * 64,
            retrieval_scope_id=None,
            permitted_document_ids=(1,),
            chunking_policy=policy,
            selection_k=10,
            evidence=tuple(
                QuestionEvidence(
                    evidence_ref=f"E{index + 1}",
                    rrf_score=0.1,
                    source=SelectedEvidenceSource(
                        chunk_id=f"{self.case_id}-{index}",
                        operation_id=UUID(int=6),
                        content=content,
                        chunk_content_sha256=sha256(content.encode()).hexdigest(),
                        document_id=1,
                        document_sha256="b" * 64,
                        source_url="https://example.invalid/synthetic-sec-fixture.htm",
                        cik="0000000001",
                        accession_number="0000000001-25-000001",
                        document_name="synthetic-sec-fixture.htm",
                        form_type="10-K",
                        filing_date=date(2025, 2, 1),
                        reporting_period=date(2024, 12, 31),
                        filing_section="financial_statements",
                        section_path="item_8",
                        section_heading="Synthetic evidence",
                        source_anchor=None,
                        part=None,
                        item="8",
                        document_pages=(),
                        start_offset=0,
                        end_offset=len(content),
                        chunk_index=index,
                        chunking_policy=policy,
                    ),
                )
                for index, content in enumerate(self.evidence)
            ),
        )


class ReviewedFixtureSet(BaseModel):
    """Version and review attribution accompany every recorded run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fixture_id: NonBlankText
    review_identity: NonBlankText
    cases: tuple[ReviewedCase, ...]

    @property
    def digest(self) -> str:
        """Return the benchmark digest that extraction runs record and verify.

        This hashes Pydantic's ``model_dump_json()``, which keeps declared
        field order instead of sorting keys as canonical JSON does. Saved runs
        are checked against this exact encoding, so keep it.
        """
        return sha256(self.model_dump_json().encode()).hexdigest()


def load_reviewed_fixtures(path: Path) -> ReviewedFixtureSet:
    """Read labels for evaluation only; production never calls this loader."""
    fixtures = ReviewedFixtureSet.model_validate(load_yaml_mapping(path))
    identities = [case.case_id for case in fixtures.cases]
    if not identities or len(identities) != len(set(identities)):
        raise ValueError("Extraction fixtures require nonempty, unique case identities")
    for case in fixtures.cases:
        resolved = resolve_reference(case.question_input(), case.reference_proposal)
        if resolved.status != case.expected_status:
            raise ValueError(
                f"Reference status differs from the rubric for {case.case_id}"
            )
    return fixtures
