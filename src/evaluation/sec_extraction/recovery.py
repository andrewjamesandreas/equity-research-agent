"""Validate saved local review work and preserve its original budget accounting."""

from collections.abc import Mapping
from pathlib import Path

from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.review_contract import review_contract
from evaluation.sec_extraction.records import (
    CaseReview,
    ExtractionReport,
    ExtractionReview,
    ReviewControlOutcome,
    ReviewExecution,
)
from evaluation.sec_extraction.review_verdicts import ReviewControlExpectation
from evaluation.sec_extraction.summary import summarize_extraction
from evaluation.sec_extraction.fixtures import (
    ReviewedFixtureSet,
)
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
    QuestionExecutionLimits,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionModelAttempt,
)
from app.config.strict_yaml_loader import load_yaml_mapping
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation


def update_review_progress(report: ExtractionReport) -> ExtractionReport:
    """Derive current verdicts and summary while retaining all execution history."""
    latest = {item.case_id: item for item in report.review_executions}
    verdicts = []
    for measurement in report.run.cases:
        execution = latest.get(measurement.case.case_id)
        verdict = execution.verdict if execution else None
        if verdict is None:
            verdict = CaseReview(
                case_id=measurement.case.case_id,
                output_digest=measurement.output_digest,
                claims=(),
                qualifiers_preserved={
                    key: False for key in measurement.case.required_qualifiers
                },
                gaps_identified={key: False for key in measurement.case.material_gaps},
                notes="Review unfinished; semantic review incomplete."
                if measurement.assessment is not None
                else "Assessment execution failed; model review skipped.",
            )
        verdicts.append(verdict)
    review = ExtractionReview(
        reviewer="sec_extraction_review_agent", cases=tuple(verdicts)
    )
    summary = summarize_extraction(
        report.run,
        review,
        review_executions=report.review_executions,
        review_configuration=report.review_configuration,
    )
    requests, cost = accounted_work(report)
    progress: dict[str, object] = {
        "budget_accounted_requests": requests,
        "budget_accounted_cost_usd": cost,
        "unrecorded_review_invocations": len(report.review_reservations),
    }
    if report.review_controls is not None:
        progress["review_calibration"] = _review_calibration(
            report.review_controls, review
        )
    if report.review_reservations:
        progress |= {
            "review_cost_usd": None,
            "estimated_cost_usd": None,
            "eligible_for_initial_route": False,
        }
    summary = summary.model_copy(update=progress)
    return report.model_copy(
        update={
            "review": review,
            "summary": summary,
            "state": "complete" if summary.review_complete else "review_incomplete",
        }
    )


def _review_calibration(
    controls: Mapping[str, ReviewControlExpectation], review: ExtractionReview
) -> dict[str, ReviewControlOutcome]:
    """Compare each control's pinned verdict with the reviewer's actual verdict."""
    outcomes = {}
    for verdict in review.cases:
        control = controls[verdict.case_id]
        expected = control.model_dump(
            mode="json", exclude={"finding_id"}, exclude_none=True
        )
        observed = (
            control.observed(verdict.finding_and_answer)
            if verdict.finding_and_answer is not None
            else None
        )
        outcomes[verdict.case_id] = ReviewControlOutcome(
            expected=expected,
            observed=observed,
            matched=expected == observed if observed is not None else None,
        )
    return outcomes


def load_resume_report(output: Path) -> ExtractionReport:
    """Reject incomplete assessment or incompatible records before any dispatch."""
    payload = load_yaml_mapping(output)
    report = ExtractionReport.model_validate(payload)
    raw_run = payload.get("run")
    if not isinstance(raw_run, dict):
        raise ValueError("Resume requires saved measurements")
    for snapshot in (raw_run.get("configuration"), payload.get("review_configuration")):
        if not isinstance(snapshot, dict) or not snapshot.get("content_digest"):
            raise ValueError("Resume requires saved configuration digests")
    if report.budget is None or report.review_configuration is None:
        raise ValueError("Resume requires saved run budgets and review configuration")
    run = report.run
    identities = [item.case.case_id for item in run.cases]
    if not identities or len(identities) != len(set(identities)):
        raise ValueError("Resume requires nonempty, unique measured case identities")
    fixtures = ReviewedFixtureSet(
        fixture_id=run.fixture_id,
        review_identity=run.fixture_review_identity,
        cases=tuple(item.case for item in run.cases),
    )
    if fixtures.digest != run.fixture_digest:
        raise ValueError(
            "Resume requires the complete saved assessment stage; fixture digest differs"
        )
    if len(run.cases) > report.budget.max_cases:
        raise ValueError("Saved cases exceed the original case ceiling")
    for configuration in (run.configuration, report.review_configuration):
        if not configuration.has_bounded_execution_limits:
            raise ValueError("Resume requires explicitly saved execution bounds")
        if (
            not set(QuestionExecutionLimits.model_fields)
            <= configuration.execution_limits.model_fields_set
        ):
            raise ValueError(
                "Resume requires all execution settings to be explicitly saved"
            )
        run.prices.validate_model(configuration)
    review_contract(report.review_configuration)
    measurements = {item.case.case_id: item for item in run.cases}
    raw_cases = raw_run.get("cases")
    if not isinstance(raw_cases, list) or any(
        not isinstance(item, dict) or not item.get("output_digest")
        for item in raw_cases
    ):
        raise ValueError("Resume requires saved measurement digests")
    for measurement in run.cases:
        if (
            measurement.assessment is not None
            and measurement.input.evidence
            and measurement.audit is None
            and report.run.mode != "review_calibration"
        ):
            raise ValueError("Resume requires complete saved assessment diagnostics")
        if (
            measurement.audit
            and measurement.audit.configuration_digest
            != run.configuration.content_digest
        ):
            raise ValueError("Assessment audit differs from the saved configuration")
    seen_attempts = set()
    for execution in report.review_executions:
        measurement = measurements.get(execution.case_id)
        if measurement is None or measurement.assessment is None:
            raise ValueError("Review execution has no successful saved measurement")
        if execution.output_digest != measurement.output_digest:
            raise ValueError("Review execution belongs to a different measured output")
        if execution.failure and execution.failure.attempts != execution.attempts:
            raise ValueError("Review failure diagnostics differ from recorded attempts")
        for index, attempt in enumerate(execution.attempts, start=1):
            if attempt.attempt_id in seen_attempts or attempt.request_number != index:
                raise ValueError(
                    "Review attempt identities are duplicated or out of order"
                )
            seen_attempts.add(attempt.attempt_id)
    for reservation in report.review_reservations:
        measurement = measurements.get(reservation.case_id)
        if (
            measurement is None
            or measurement.assessment is None
            or reservation.output_digest != measurement.output_digest
        ):
            raise ValueError(
                "Review reservation belongs to a different measured output"
            )
    # Validate saved verdicts before rebuilding placeholders for unfinished cases.
    if report.review is not None:
        summarize_extraction(
            run,
            report.review,
            review_executions=report.review_executions,
            review_configuration=report.review_configuration,
        )
    elif any(item.verdict for item in report.review_executions):
        raise ValueError("Completed executions require saved review verdicts")
    updated = update_review_progress(report)
    if report.state == "complete" and updated.state != "complete":
        raise ValueError("Complete report has unfinished required reviews")
    return updated


def recover_committed_finding_reviews(
    report: ExtractionReport, saved: SavedAssessmentEvaluation
) -> ExtractionReport:
    """Verify the durable review pins and reconcile rows saved ahead of the local file."""
    reviewer = report.review_configuration
    if reviewer is None or report.budget is None:
        raise ValueError("Resume requires saved run budgets and review configuration")
    run = report.run
    pins = {
        "assessment_configuration": run.configuration.model_dump(mode="json"),
        "review_configuration": reviewer.model_dump(mode="json"),
        "budget": report.budget.model_dump(mode="json"),
        "prices": run.prices.model_dump(mode="json"),
        "envelope": report.envelope.model_dump(mode="json")
        if report.envelope
        else None,
        "review_controls": (
            {
                key: value.model_dump(mode="json")
                for key, value in report.review_controls.items()
            }
            if report.review_controls is not None
            else None
        ),
    }
    for key, value in pins.items():
        if saved.run.snapshot.get(key) != value:
            raise ValueError(f"Saved {key} differs from the durable review checkpoint")
    if (
        saved.run.id != report.run_id
        or saved.run.benchmark_id != run.fixture_id
        or saved.run.benchmark_digest != run.fixture_digest
        or saved.run.configuration_digest != run.configuration.content_digest
        or len(saved.cases) != len(run.cases)
    ):
        raise ValueError(
            "Saved run identity differs from the durable review checkpoint"
        )

    for row, measurement in zip(saved.cases, run.cases, strict=True):
        if (
            row.case_id != measurement.case.case_id
            or row.output_digest != measurement.output_digest
            or row.snapshot.get("measurement") != measurement.model_dump(mode="json")
        ):
            raise ValueError(
                "Saved measurement differs from the durable review checkpoint"
            )
    executions = committed_review_executions(saved, reviewer)
    if any(execution not in executions for execution in report.review_executions):
        raise ValueError("Local review executions differ from the durable checkpoint")

    return update_review_progress(
        report.model_copy(
            update={"review_executions": executions, "review_reservations": ()}
        )
    )


def committed_review_executions(
    saved: SavedAssessmentEvaluation, reviewer: ModelConfiguration
) -> tuple[ReviewExecution, ...]:
    """Return the committed reviews resume adopts once no durable review is open.

    This is the database half of resume's acceptance rule. Resume also checks
    the local report against these rows; a saved-run check, which reads only
    the database, applies this half alone.

    Raises:
        ValueError: A review invocation is unfinished, a review reservation is
            unanswered, or a committed review differs from its case output or
            the reviewer's rubric.
    """
    if any(
        (row.snapshot.get("active_invocations") or {}).get("review") is not None
        for row in saved.cases
    ):
        raise ValueError(
            "An unfinished durable review invocation requires reconciliation"
        )
    if any(
        row.phase == "review" and row.outcome == "reserved" for row in saved.attempts
    ):
        raise ValueError(
            "An unanswered durable review reservation requires reconciliation"
        )
    cases = {row.id: row for row in saved.cases}
    executions = []
    for row in sorted(
        saved.reviews, key=lambda row: (row.completed_at, row.review_order)
    ):
        case = cases.get(row.case_record_id)
        execution = ReviewExecution.model_validate(row.snapshot)
        if (
            case is None
            or execution.case_id != case.case_id
            or row.output_digest != case.output_digest
            or execution.output_digest != case.output_digest
            or row.rubric_version != reviewer.validator_version
            or row.status != ("completed" if execution.verdict else "failed")
        ):
            raise ValueError("Committed review differs from the saved output or rubric")
        executions.append(execution)
    return tuple(executions)


def _reserved_cost(
    attempts: tuple[QuestionModelAttempt, ...],
    limits: QuestionExecutionLimits,
    prices: TokenPrices,
) -> float:
    # Unknown past usage is reserved, never presented as observed usage.
    return sum(prices.attempt_cost(attempt, reserve=limits) for attempt in attempts)


def accounted_work(report: ExtractionReport) -> tuple[int, float]:
    """Charge all past work, conservatively reserving unknown provider usage."""
    prices = report.run.prices
    requests = 0
    cost = 0.0
    for measurement in report.run.cases:
        requests += len(measurement.attempts)
        cost += _reserved_cost(
            measurement.attempts, report.run.configuration.execution_limits, prices
        )
    reviewer = report.review_configuration
    if reviewer is None:
        raise ValueError("Review configuration is required for budget accounting")
    for execution in report.review_executions:
        requests += len(execution.attempts)
        cost += _reserved_cost(execution.attempts, reviewer.execution_limits, prices)
    requests += len(report.review_reservations) * reviewer.execution_limits.max_requests
    cost += len(report.review_reservations) * prices.allowance_cost(
        reviewer.execution_limits
    )
    return requests, cost


def validate_remaining_budget(report: ExtractionReport) -> None:
    """Check prior charged work plus the full worst-case unfinished review stage."""
    if report.budget is None or report.review_configuration is None:
        raise ValueError("Resume requires original budgets and review configuration")
    completed = {item.case_id for item in report.review_executions if item.verdict}
    remaining = sum(
        item.assessment is not None and item.case.case_id not in completed
        for item in report.run.cases
    )
    if remaining == 0:
        return
    requests, cost = accounted_work(report)
    limits = report.review_configuration.execution_limits
    if requests + remaining * limits.max_requests > report.budget.max_requests:
        raise ValueError("Remaining review work exceeds the original request ceiling")
    if (
        cost + remaining * report.run.prices.allowance_cost(limits)
        > report.budget.max_estimated_cost_usd
    ):
        raise ValueError("Remaining review work exceeds the original cost ceiling")
