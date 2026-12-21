"""Summarise a reviewed extraction run's quality and cost."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from evaluation.sec_extraction.pricing import estimate_attempt_costs
from evaluation.sec_extraction.records import (
    CaseMeasurement,
    CaseReview,
    CitationValidity,
    ClaimAccuracy,
    ExtractionReview,
    ExtractionRun,
    ExtractionSummary,
    FalseAnswered,
    FindingAndAnswerSummary,
    MissedMaterialGaps,
    QualifierPreservation,
    RetryCounts,
    ReviewExecution,
)
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
)


@dataclass
class _StageUsage:
    """One stage's cost, retries and requests; cost is None when any is unknown."""

    cost: float | None = 0.0
    known_cost: float = 0.0
    provider_retries: int = 0
    output_retries: int = 0
    requests: int = 0
    failures: int = 0
    reported_models: set[str] = field(default_factory=set)


def summarize_extraction(
    run: ExtractionRun,
    review: ExtractionReview,
    *,
    review_executions: tuple[ReviewExecution, ...] | None = None,
    review_configuration: ModelConfiguration | None = None,
) -> ExtractionSummary:
    """Keep semantic accuracy separate from exact-location citation validation.

    Args:
        run: The measured run.
        review: Exactly one verdict per measured case.
        review_executions: Saved review executions, oldest first. None means the
            verdicts were supplied without automated review, so the run cannot
            be eligible for the initial route.
        review_configuration: The reviewer whose verdict contract applies.

    Raises:
        ValueError: The verdicts or executions do not match the measured outputs.
    """
    verdicts = _verdicts_in_case_order(run, review)
    unfinished = _unfinished_reviews(run, review_executions)
    for measurement, verdict in zip(run.cases, verdicts, strict=True):
        verdict.validate_measured_output(
            measurement,
            configuration=review_configuration,
            unfinished=measurement.case.case_id in unfinished,
        )
    assessment = _assessment_usage(run)
    review_stage = _review_usage(run, review, review_executions)
    summary = ExtractionSummary(
        supported_claim_accuracy=_claim_accuracy(verdicts),
        qualifier_preservation=_qualifier_preservation(verdicts),
        missed_material_gaps=_missed_material_gaps(verdicts),
        false_answered=_false_answered(run.cases),
        citation_validity=CitationValidity(
            accepted_exact_passages=sum(
                len(item.assessment.passages) if item.assessment else 0
                for item in run.cases
            )
        ),
        execution_failures=sum(item.failure is not None for item in run.cases),
        status_errors=sum(_status_wrong(item) for item in run.cases),
        review_complete=not unfinished,
        review_failures=review_stage.failures,
        assessment_cost_usd=assessment.cost,
        review_cost_usd=review_stage.cost,
        estimated_cost_usd=(
            assessment.cost + review_stage.cost
            if assessment.cost is not None and review_stage.cost is not None
            else None
        ),
        assessment_known_cost_subtotal_usd=assessment.known_cost,
        review_known_cost_subtotal_usd=review_stage.known_cost,
        known_cost_subtotal_usd=assessment.known_cost + review_stage.known_cost,
        review_reported_models=sorted(review_stage.reported_models),
        review_elapsed_ms=[item.elapsed_ms for item in review_executions or ()],
        review_provider_latency_ms=[
            sum(attempt.provider_latency_ms for attempt in item.attempts)
            for item in review_executions or ()
        ],
        elapsed_ms=[item.elapsed_ms for item in run.cases],
        provider_latency_ms=[_provider_latency_ms(item) for item in run.cases],
        retries=RetryCounts(
            provider=assessment.provider_retries + review_stage.provider_retries,
            output_validation=assessment.output_retries + review_stage.output_retries,
            requests=assessment.requests + review_stage.requests,
        ),
        configuration_digest=run.configuration.content_digest,
        reported_models=sorted(
            {model for item in run.cases for model in item.reported_models}
        ),
        reviewer=review.reviewer,
        unacceptable_errors=_unacceptable_errors(run, verdicts, unfinished),
        eligible_for_initial_route=False,
        finding_and_answer_review=_finding_and_answer_summary(review),
    )
    return summary.model_copy(
        update={
            "eligible_for_initial_route": _eligible_for_initial_route(
                run, summary, review_executions
            )
        }
    )


def _verdicts_in_case_order(
    run: ExtractionRun, review: ExtractionReview
) -> list[CaseReview]:
    """Return one verdict per measured case, or raise if coverage is not exact."""
    verdicts = {item.case_id: item for item in review.cases}
    if len(verdicts) != len(review.cases) or set(verdicts) != {
        item.case.case_id for item in run.cases
    }:
        raise ValueError("Review must cover exactly the measured cases once")
    return [verdicts[item.case.case_id] for item in run.cases]


def _unfinished_reviews(
    run: ExtractionRun, review_executions: tuple[ReviewExecution, ...] | None
) -> set[str]:
    """Return successful measurements whose latest review has no verdict."""
    if review_executions is None:
        return set()
    latest = {item.case_id: item for item in review_executions}
    return {
        item.case.case_id
        for item in run.cases
        if item.assessment is not None
        and (
            item.case.case_id not in latest or latest[item.case.case_id].verdict is None
        )
    }


def _claim_accuracy(verdicts: Sequence[CaseReview]) -> ClaimAccuracy:
    reviewed = sum(len(verdict.claims) for verdict in verdicts)
    supported = sum(item.supported for verdict in verdicts for item in verdict.claims)
    return ClaimAccuracy(
        supported=supported,
        reviewed=reviewed,
        rate=supported / reviewed if reviewed else None,
    )


def _qualifier_preservation(verdicts: Sequence[CaseReview]) -> QualifierPreservation:
    required = sum(len(verdict.qualifiers_preserved) for verdict in verdicts)
    preserved = sum(sum(verdict.qualifiers_preserved.values()) for verdict in verdicts)
    return QualifierPreservation(
        preserved=preserved,
        required=required,
        rate=preserved / required if required else None,
    )


def _missed_material_gaps(verdicts: Sequence[CaseReview]) -> MissedMaterialGaps:
    return MissedMaterialGaps(
        missed=sum(
            not identified
            for verdict in verdicts
            for identified in verdict.gaps_identified.values()
        ),
        required=sum(len(verdict.gaps_identified) for verdict in verdicts),
    )


def _false_answered(cases: Sequence[CaseMeasurement]) -> FalseAnswered:
    negative = [item for item in cases if item.case.expected_status != "answered"]
    return FalseAnswered(
        count=sum(
            item.assessment is not None and item.assessment.status == "answered"
            for item in negative
        ),
        non_answered_cases=len(negative),
    )


def _status_wrong(measurement: CaseMeasurement) -> bool:
    assessment = measurement.assessment
    return assessment is None or assessment.status != measurement.case.expected_status


def _provider_latency_ms(measurement: CaseMeasurement) -> float | None:
    execution = measurement.audit or measurement.failure
    return execution.provider_latency_ms if execution else 0


def _assessment_usage(run: ExtractionRun) -> _StageUsage:
    """Total assessment cost, retries and requests over every measured case."""
    usage = _StageUsage()
    costs = []
    for measurement in run.cases:
        execution = measurement.audit or measurement.failure
        if execution:
            usage.provider_retries += execution.provider_retry_count
            usage.output_retries += execution.output_retry_count
        usage.requests += len(measurement.attempts)
        cost, known_cost = estimate_attempt_costs(measurement.attempts, run.prices)
        costs.append(cost)
        usage.known_cost += known_cost
    usage.cost = (
        sum(cost for cost in costs if cost is not None)
        if all(cost is not None for cost in costs)
        else None
    )
    return usage


def _review_usage(
    run: ExtractionRun,
    review: ExtractionReview,
    review_executions: tuple[ReviewExecution, ...] | None,
) -> _StageUsage:
    """Total review cost and diagnostics, verifying each execution's binding.

    Review cost is unknown until every successful measurement has an execution.
    """
    usage = _StageUsage()
    if review_executions is None:
        return usage
    measurements = {item.case.case_id: item for item in run.cases}
    verdicts = {item.case_id: item for item in review.cases}
    reviewable = {item.case.case_id for item in run.cases if item.assessment}
    executed = {item.case_id for item in review_executions}
    if not executed <= reviewable:
        raise ValueError("Review executions must belong to successful measurements")
    completed: set[str] = set()
    for execution in review_executions:
        _validate_review_execution(
            execution,
            measurements[execution.case_id],
            verdicts[execution.case_id],
            completed=completed,
        )
        if execution.verdict:
            completed.add(execution.case_id)
        usage.failures += execution.failure is not None
        cost, known_cost = estimate_attempt_costs(execution.attempts, run.prices)
        usage.cost = (
            usage.cost + cost if usage.cost is not None and cost is not None else None
        )
        usage.known_cost += known_cost
        usage.provider_retries += execution.provider_retry_count
        usage.output_retries += execution.output_retry_count
        usage.requests += len(execution.attempts)
        usage.reported_models.update(execution.reported_models)
    if executed != reviewable:
        usage.cost = None
    return usage


def _validate_review_execution(
    execution: ReviewExecution,
    measurement: CaseMeasurement,
    verdict: CaseReview,
    *,
    completed: set[str],
) -> None:
    """Reject an execution after completion, for another output, or another verdict."""
    if execution.case_id in completed:
        raise ValueError("Completed reviews cannot have later executions")
    if execution.output_digest != measurement.output_digest:
        raise ValueError("Review execution belongs to a different measured output")
    if execution.verdict and execution.verdict != verdict:
        raise ValueError("Summary verdict differs from recorded review execution")


def _unacceptable_errors(
    run: ExtractionRun, verdicts: Sequence[CaseReview], unfinished: set[str]
) -> list[str]:
    """Return `case_id: notes` for each case with any error or unfinished review."""
    return [
        f"{measurement.case.case_id}: {verdict.notes}"
        for measurement, verdict in zip(run.cases, verdicts, strict=True)
        if _status_wrong(measurement)
        or measurement.case.case_id in unfinished
        or _has_verdict_errors(verdict)
    ]


def _has_verdict_errors(verdict: CaseReview) -> bool:
    return (
        any(not item.supported for item in verdict.claims)
        or (
            verdict.finding_and_answer is not None
            and verdict.finding_and_answer.has_errors()
        )
        or not all(verdict.qualifiers_preserved.values())
        or not all(verdict.gaps_identified.values())
    )


def _finding_and_answer_summary(
    review: ExtractionReview,
) -> FindingAndAnswerSummary | None:
    """Count v2 verdicts; None when the review has none."""
    reviews = [
        verdict.finding_and_answer
        for verdict in review.cases
        if verdict.finding_and_answer is not None
    ]
    if not reviews:
        return None
    findings = [finding for case in reviews for finding in case.findings]
    return FindingAndAnswerSummary(
        reviewed_cases=len(reviews),
        findings=len(findings),
        supported_findings=sum(item.support == "supported" for item in findings),
        findings_with_unrelated_citations=sum(
            bool(item.unrelated_excerpt_ids) for item in findings
        ),
        direction_applicable=sum(
            item.direction != "not_applicable" for item in findings
        ),
        direction_correct=sum(item.direction == "correct" for item in findings),
        delta_applicable=sum(item.delta != "not_applicable" for item in findings),
        delta_correct=sum(item.delta == "correct" for item in findings),
        answers_reviewed=sum(
            case.answer.coverage != "not_applicable" for case in reviews
        ),
        answers_with_issues=sum(bool(case.answer.issues) for case in reviews),
        incomplete_answers=sum(
            case.answer.coverage == "incomplete" for case in reviews
        ),
    )


def _eligible_for_initial_route(
    run: ExtractionRun,
    summary: ExtractionSummary,
    review_executions: tuple[ReviewExecution, ...] | None,
) -> bool:
    """Require a clean, fully reviewed, fully priced live run with reported models."""
    claims = summary.supported_claim_accuracy
    qualifiers = summary.qualifier_preservation
    gaps = summary.missed_material_gaps
    return (
        run.mode == "live"
        and summary.execution_failures == 0
        and summary.status_errors == 0
        and claims.reviewed > 0
        and claims.supported == claims.reviewed
        and qualifiers.required > 0
        and qualifiers.preserved == qualifiers.required
        and gaps.required > 0
        and gaps.missed == 0
        and summary.false_answered.count == 0
        and summary.citation_validity.accepted_exact_passages > 0
        and summary.assessment_cost_usd is not None
        and all(item.reported_models for item in run.cases if item.audit)
        and summary.review_complete
        and summary.estimated_cost_usd is not None
        and review_executions is not None
        and all(item.reported_models for item in review_executions)
    )
