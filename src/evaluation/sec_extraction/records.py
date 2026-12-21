"""Saved extraction records: measurements, reviews, the summary and the report."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    model_validator,
)

from app.domain.contract_types import NonBlankText, canonical_content_digest
from evaluation.sec_extraction.configuration import AssessmentEvaluationEnvelope
from evaluation.sec_extraction.fixtures import ReviewedCase
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.review_contract import review_contract
from evaluation.sec_extraction.review_verdicts import (
    ClaimReview,
    FindingAndAnswerReview,
    ReviewControlExpectation,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.contracts import (
    EmptyEvidenceAssessment,
    QuestionAssessment,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionFailure,
    QuestionModelAttempt,
    SuccessfulQuestionExecution,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)


class EvaluationModel(BaseModel):
    """Base for saved evaluation records: immutable and closed to unknown keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def provider_attempts(
    execution: SuccessfulQuestionExecution | QuestionExecutionFailure | None,
) -> tuple[QuestionModelAttempt, ...]:
    """Return the provider attempts recorded by an audit or a failure."""
    if isinstance(execution, SuccessfulQuestionExecution):
        return execution.provider_attempts
    return execution.attempts if execution else ()


class CaseMeasurement(EvaluationModel):
    """One case's assessment output or failure, bound to its input by a digest."""

    case: ReviewedCase
    input: QuestionAssessmentInput
    assessment: QuestionAssessment | EmptyEvidenceAssessment | None
    audit: SuccessfulQuestionExecution | None = None
    failure: QuestionExecutionFailure | None = None
    elapsed_ms: float = Field(ge=0, allow_inf_nan=False)
    estimated_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    reported_models: tuple[str, ...] = ()
    output_digest: str = ""

    @property
    def attempts(self) -> tuple[QuestionModelAttempt, ...]:
        """Return the provider attempts recorded by the audit or the failure."""
        return provider_attempts(self.audit or self.failure)

    @model_validator(mode="after")
    def validate_measurement(self) -> "CaseMeasurement":
        """Require an assessment or failure and verify its measurement digest."""
        if (self.assessment is None) != (self.failure is not None):
            raise ValueError("Measurement requires either an assessment or a failure")
        digest = canonical_content_digest(self, exclude={"output_digest"})
        if self.output_digest and self.output_digest != digest:
            raise ValueError("Measurement digest differs from recorded input/output")
        object.__setattr__(self, "output_digest", digest)
        return self


class ExtractionRun(EvaluationModel):
    """A measured run: its configuration, prices, fixture identity and cases."""

    mode: Literal["live", "fake", "review_calibration"]
    created_at: datetime
    configuration: AssessmentConfiguration
    fixture_id: str
    fixture_digest: str
    fixture_review_identity: str
    prices: TokenPrices
    packages: dict[str, str]
    cases: tuple[CaseMeasurement, ...]


class CaseReview(EvaluationModel):
    """Semantic judgments bound to the exact measured output."""

    case_id: NonBlankText
    output_digest: NonBlankText
    claims: tuple[ClaimReview, ...]
    qualifiers_preserved: dict[str, StrictBool]
    gaps_identified: dict[str, StrictBool]
    notes: NonBlankText
    finding_and_answer: FindingAndAnswerReview | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    def validate_measured_output(
        self,
        measurement: CaseMeasurement,
        *,
        configuration: ModelConfiguration | None = None,
        unfinished: bool = False,
    ) -> None:
        """Check the review's binding, rubric and actual finding and excerpt IDs."""
        if (self.case_id, self.output_digest) != (
            measurement.case.case_id,
            measurement.output_digest,
        ):
            raise ValueError("Semantic review belongs to a different measured output")
        case = measurement.case
        if set(self.qualifiers_preserved) != set(case.required_qualifiers) or set(
            self.gaps_identified
        ) != set(case.material_gaps):
            raise ValueError(
                "Review does not cover the case's qualifier and gap rubric"
            )
        assessment = measurement.assessment
        if unfinished or assessment is None:
            if (
                self.finding_and_answer is not None
                or self.claims
                or any(self.qualifiers_preserved.values())
                or any(self.gaps_identified.values())
            ):
                raise ValueError(
                    "Failed executions cannot supply passing semantic judgments"
                )
            return
        if configuration is not None and (self.finding_and_answer is not None) != (
            review_contract(configuration).grades_findings
        ):
            raise ValueError("Verdict does not match the saved reviewer contract")
        if self.finding_and_answer is not None:
            if self.claims:
                raise ValueError(
                    "A finding and answer review cannot include legacy claims"
                )
            self.finding_and_answer.validate_assessment(assessment)
        elif (assessment.answer or assessment.findings) and not self.claims:
            raise ValueError(f"Factual outputs require claim review: {case.case_id}")


class ExtractionReview(EvaluationModel):
    """The current verdict for every measured case, by one reviewer."""

    reviewer: NonBlankText
    cases: tuple[CaseReview, ...]


class ReviewExecution(EvaluationModel):
    """Evaluation-owned review diagnostics without an assessment proposal."""

    case_id: NonBlankText
    output_digest: NonBlankText
    verdict: CaseReview | None = None
    failure: QuestionExecutionFailure | None = None
    attempts: tuple[QuestionModelAttempt, ...] = ()
    model_messages: tuple[dict[str, JsonValue], ...] = ()
    model_usage: dict[str, JsonValue] | None = None
    reported_models: tuple[str, ...] = ()
    started_at: datetime
    completed_at: datetime
    elapsed_ms: float = Field(ge=0, allow_inf_nan=False)
    provider_retry_count: int = Field(ge=0, strict=True)
    output_retry_count: int = Field(ge=0, strict=True)
    provider_capacity_wait_ms: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_execution(self) -> "ReviewExecution":
        """Verify the sole outcome, case identity, and ordering of timestamps."""
        if (self.verdict is None) == (self.failure is None):
            raise ValueError("Review execution requires either a verdict or a failure")
        if self.verdict and (
            self.verdict.case_id != self.case_id
            or self.verdict.output_digest != self.output_digest
        ):
            raise ValueError("Review verdict differs from its execution identity")
        if self.completed_at < self.started_at:
            raise ValueError("Review completed before it started")
        return self


class EvaluationBudget(EvaluationModel):
    """Original whole-run ceilings, retained across review recovery."""

    max_cases: int = Field(gt=0, strict=True)
    max_requests: int = Field(gt=0, strict=True)
    max_estimated_cost_usd: float = Field(ge=0, allow_inf_nan=False)


class ReviewReservation(EvaluationModel):
    """A dispatch whose diagnostics have not been saved; usage remains unknown."""

    case_id: NonBlankText
    output_digest: NonBlankText


class ClaimAccuracy(EvaluationModel):
    """Supported v1 claims out of those reviewed; rate is None with none reviewed."""

    supported: int
    reviewed: int
    rate: float | None


class QualifierPreservation(EvaluationModel):
    """Required qualifiers the outputs preserved; rate is None with none required."""

    preserved: int
    required: int
    rate: float | None


class MissedMaterialGaps(EvaluationModel):
    """Required material gaps the outputs failed to identify."""

    missed: int
    required: int


class FalseAnswered(EvaluationModel):
    """Cases answered although their expected status was not `answered`."""

    count: int
    non_answered_cases: int


class CitationValidity(EvaluationModel):
    """Exact-location citation checks, which say nothing about entailment."""

    accepted_exact_passages: int
    invalid_published_passages: int = 0
    note: str = (
        "Exact locations validated by the production path; "
        "this is not entailment accuracy."
    )


class RetryCounts(EvaluationModel):
    """Retries and provider requests across both stages."""

    provider: int
    output_validation: int
    requests: int


class FindingAndAnswerSummary(EvaluationModel):
    """Counts over v2 finding and answer verdicts.

    An `*_applicable` count excludes findings whose verdict is `not_applicable`;
    `answers_reviewed` likewise excludes answers whose coverage is.
    """

    reviewed_cases: int
    findings: int
    supported_findings: int
    findings_with_unrelated_citations: int
    direction_applicable: int
    direction_correct: int
    delta_applicable: int
    delta_correct: int
    answers_reviewed: int
    answers_with_issues: int
    incomplete_answers: int


class ReviewControlOutcome(EvaluationModel):
    """A calibration control's pinned verdict beside the reviewer's actual one.

    `observed` and `matched` are None until the reviewer returns a v2 verdict.
    """

    expected: dict[str, JsonValue]
    observed: dict[str, str | None] | None
    matched: bool | None


SavedNumber = int | float
"""A summary number saved as computed: an integer total stays an integer."""


def _omitted_if_none(value: object) -> bool:
    return value is None


class ExtractionSummary(EvaluationModel):
    """Quality and cost totals for one run, kept apart from citation validity.

    Field order is the saved key order. A cost is None when any priced
    attempt lacks reported usage or the stage is unfinished; each
    `*_known_cost_subtotal_usd` sums only reported usage.

    Attributes:
        execution_failures: Cases whose assessment failed.
        status_errors: Cases without an assessment or with the wrong status.
        review_complete: Every successful measurement has a review verdict.
        review_failures: Review executions that ended in failure.
        assessment_cost_usd: Assessment-stage cost.
        review_cost_usd: Review-stage cost.
        estimated_cost_usd: Both stages' cost.
        review_reported_models: Models the provider reported for review.
        review_elapsed_ms: Wall time per review execution, in order.
        review_provider_latency_ms: Provider latency per review execution.
        elapsed_ms: Wall time per measured case, in order.
        provider_latency_ms: Provider latency per measured case; None if unrecorded.
        configuration_digest: The assessment configuration's content digest.
        reported_models: Models the provider reported for assessment.
        reviewer: The reviewer named by the verdicts.
        unacceptable_errors: `case_id: notes` for each case with an error or
            unfinished review.
        eligible_for_initial_route: A live run passed every quality, cost and
            reporting gate.
        finding_and_answer_review: v2 totals; omitted without v2 verdicts.
        budget_accounted_requests: Requests charged to the run budget,
            reserving unknown usage. Set by review recovery; otherwise omitted.
        budget_accounted_cost_usd: Cost charged to the run budget, likewise.
        unrecorded_review_invocations: Review dispatches without saved
            diagnostics. Set by review recovery; otherwise omitted.
        review_calibration: Each calibration control's outcome by case;
            omitted outside calibration.
    """

    supported_claim_accuracy: ClaimAccuracy
    qualifier_preservation: QualifierPreservation
    missed_material_gaps: MissedMaterialGaps
    false_answered: FalseAnswered
    citation_validity: CitationValidity
    execution_failures: int
    status_errors: int
    review_complete: bool
    review_failures: int
    assessment_cost_usd: SavedNumber | None
    review_cost_usd: float | None
    estimated_cost_usd: float | None
    assessment_known_cost_subtotal_usd: float
    review_known_cost_subtotal_usd: float
    known_cost_subtotal_usd: float
    review_reported_models: list[str]
    review_elapsed_ms: list[float]
    review_provider_latency_ms: list[SavedNumber]
    elapsed_ms: list[float]
    provider_latency_ms: list[SavedNumber | None]
    retries: RetryCounts
    configuration_digest: str
    reported_models: list[str]
    reviewer: str
    unacceptable_errors: list[str]
    eligible_for_initial_route: bool
    finding_and_answer_review: FindingAndAnswerSummary | None = Field(
        default=None, exclude_if=_omitted_if_none
    )
    budget_accounted_requests: int | None = Field(
        default=None, exclude_if=_omitted_if_none
    )
    budget_accounted_cost_usd: float | None = Field(
        default=None, exclude_if=_omitted_if_none
    )
    unrecorded_review_invocations: int | None = Field(
        default=None, exclude_if=_omitted_if_none
    )
    review_calibration: dict[str, ReviewControlOutcome] | None = Field(
        default=None, exclude_if=_omitted_if_none
    )


class ExtractionReport(EvaluationModel):
    """Keep measured inputs and diagnostics together while quality review is pending."""

    run: ExtractionRun
    run_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    state: Literal["awaiting_review", "reviewing", "complete", "review_incomplete"] = (
        "awaiting_review"
    )
    review_configuration: ModelConfiguration | None = None
    review_executions: tuple[ReviewExecution, ...] = ()
    review: ExtractionReview | None = None
    summary: ExtractionSummary | None = None
    budget: EvaluationBudget | None = None
    review_reservations: tuple[ReviewReservation, ...] = ()
    envelope: AssessmentEvaluationEnvelope | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    review_controls: dict[str, ReviewControlExpectation] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_review_controls(self) -> "ExtractionReport":
        """Bind each calibration control to its prewritten finding and v2 rubric."""
        if self.run.mode != "review_calibration":
            if self.review_controls is not None:
                raise ValueError("Only calibration reports accept review controls")
            return self
        if (
            self.review_configuration is None
            or not review_contract(self.review_configuration).grades_findings
            or self.review_controls is None
            or set(self.review_controls)
            != {item.case.case_id for item in self.run.cases}
        ):
            raise ValueError("Calibration requires v2 review and one control per case")
        for item in self.run.cases:
            if (
                item.audit
                or not item.assessment
                or not any(
                    finding.finding_id
                    == self.review_controls[item.case.case_id].finding_id
                    for finding in item.assessment.findings
                )
            ):
                raise ValueError("Calibration controls require prewritten findings")
        return self
