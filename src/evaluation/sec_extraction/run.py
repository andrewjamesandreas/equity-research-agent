"""Measure and automatically review SEC question assessments in one bounded run."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict
from uuid import UUID

import click
import yaml
from click.core import ParameterSource

from evaluation.common import provenance
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    load_assessment_evaluation_configuration,
    review_configuration,
)
from evaluation.sec_extraction.checkpoint import (
    AssessmentEvaluationCheckpoint,
    SourceDocumentSnapshot,
    run_checkpoint,
)
from evaluation.sec_extraction.checkpoint_contract import (
    AssessmentEvaluationCheckpointError,
    RunCheckpoint,
)
from evaluation.sec_extraction.measure import measure_extraction
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import (
    EvaluationBudget,
    ExtractionReport,
    ExtractionRun,
    ReviewReservation,
)
from evaluation.sec_extraction.fixtures import (
    BENCHMARKS_DIR,
    load_reviewed_fixtures,
    ReviewedFixtureSet,
)
from evaluation.sec_extraction.plan import (
    DEFAULT_BUDGET,
    EvaluationPlan,
    EvaluationRequest,
    plan_evaluation,
    source_document,
)
from evaluation.common.output import (
    write_evaluation_yaml,
)
from evaluation.sec_extraction.review_contract import review_contract
from evaluation.sec_extraction.reviewer import (
    ReviewExecutionCancelled,
    review_request_snapshot,
    run_review_agent,
    validate_review_input_bytes,
)
from evaluation.sec_extraction.review_controls import (
    prepare_review_controls,
)
from evaluation.sec_extraction.recovery import (
    load_resume_report,
    recover_committed_finding_reviews,
    update_review_progress,
    validate_remaining_budget,
)
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.agent import (
    validate_question_model_settings,
)
from app.config.strict_yaml_loader import load_yaml_mapping
from database.session import get_db


async def evaluate_extraction(
    plan: EvaluationPlan,
    output: Path,
    *,
    checkpoint: AssessmentEvaluationCheckpoint | None = None,
    parent_run_id: UUID | None = None,
    rerun_provenance: dict | None = None,
) -> ExtractionReport:
    """Save all measurements before sequential review, updating the same report."""
    run_id = (
        await checkpoint.create_run(
            plan.fixtures,
            plan.assessment,
            plan.reviewer,
            plan.prices,
            plan.budget,
            envelope=plan.envelope,
            source_documents=plan.source_documents,
            prepared_inputs=plan.prepared_inputs,
            parent_run_id=parent_run_id,
            rerun_provenance=rerun_provenance,
        )
        if checkpoint is not None
        else None
    )

    saved_run = run_checkpoint(checkpoint, run_id)
    report = ExtractionReport(
        run=await measure_extraction(plan, mode="live", checkpoint=saved_run),
        run_id=run_id,
        review_configuration=plan.reviewer,
        budget=plan.budget,
        envelope=plan.envelope,
    )
    write_evaluation_yaml(output, report.model_dump(mode="json"))
    return await _finish_review(report, output, checkpoint=saved_run)


async def resume_extraction(
    output: Path, *, checkpoint: AssessmentEvaluationCheckpoint | None = None
) -> ExtractionReport:
    """Resume only review using validated saved measurements and original bounds."""
    report = load_resume_report(output)
    reviewer = report.review_configuration
    if reviewer is None:
        raise ValueError("Review configuration is required")
    contract = review_contract(reviewer)
    if contract.grader is None and report.state == "complete":
        # A complete report from a retired grader stays readable; it needs no grading.
        return report
    contract.require_grader()
    run_id = report.run_id
    if checkpoint is not None and run_id is not None:
        saved = await checkpoint.load(run_id)
        if saved is None:
            raise ValueError("Resume requires the durable v2 review checkpoint")
        report = recover_committed_finding_reviews(report, saved)
        if report.state == "complete" and saved.run.status != "complete":
            await checkpoint.bind(run_id).save_summary(
                _summary_snapshot(report), complete=True
            )
        write_evaluation_yaml(output, report.model_dump(mode="json"))
    elif report.state != "complete" and run_id is not None:
        raise ValueError("Resume requires the durable v2 review checkpoint")
    validate_remaining_budget(report)
    if report.state == "complete":
        return report
    return await _finish_review(
        report, output, checkpoint=run_checkpoint(checkpoint, run_id)
    )


def prepare_review_calibration(
    reviewer: ModelConfiguration,
    prices: TokenPrices,
    budget: EvaluationBudget,
) -> tuple[ReviewedFixtureSet, ExtractionReport]:
    """Preflight only the pinned reviewer against the prewritten control answers."""
    if (
        review_contract(reviewer).grader is None
        or not reviewer.has_bounded_execution_limits
    ):
        raise ValueError(
            "Calibration requires a v2 reviewer with explicit execution bounds"
        )
    validate_question_model_settings(reviewer)
    prices.validate_model(reviewer)
    fixtures, measurements, expected = prepare_review_controls()
    if len(measurements) > budget.max_cases:
        raise ValueError("Calibration controls exceed the case ceiling")
    assessment = candidate_configuration()
    prices.validate_model(assessment)
    report = ExtractionReport(
        run=ExtractionRun(
            mode="review_calibration",
            created_at=datetime.now(timezone.utc),
            configuration=assessment,
            fixture_id=fixtures.fixture_id,
            fixture_digest=fixtures.digest,
            fixture_review_identity=fixtures.review_identity,
            prices=prices,
            packages=provenance.runtime_packages(),
            cases=measurements,
        ),
        review_configuration=reviewer,
        budget=budget,
        review_controls=expected,
    )
    validate_remaining_budget(report)
    for measurement in measurements:
        validate_review_input_bytes(measurement, reviewer)
    return fixtures, report


async def calibrate_review(
    reviewer: ModelConfiguration,
    prices: TokenPrices,
    budget: EvaluationBudget,
    output: Path,
    *,
    checkpoint: AssessmentEvaluationCheckpoint | None = None,
) -> ExtractionReport:
    """Review the portable controls without generating assessment outputs."""
    fixtures, report = prepare_review_calibration(reviewer, prices, budget)
    run_id = None
    if checkpoint is not None:
        source = Path(__file__).with_name("review_controls.py")
        run_id = await checkpoint.create_run(
            fixtures,
            report.run.configuration,
            reviewer,
            prices,
            budget,
            source_documents={"review_controls": source_document(source)},
            review_controls=report.model_dump(mode="json")["review_controls"],
        )
        report = report.model_copy(update={"run_id": run_id})
    saved_run = run_checkpoint(checkpoint, run_id)
    for measurement in report.run.cases:
        await saved_run.save_case(measurement)
    write_evaluation_yaml(output, report.model_dump(mode="json"))
    return await _finish_review(report, output, checkpoint=saved_run)


async def _finish_review(
    report: ExtractionReport,
    output: Path,
    *,
    checkpoint: RunCheckpoint,
) -> ExtractionReport:
    reviewer = report.review_configuration
    if reviewer is None:
        raise ValueError("Review configuration is required")
    completed = {item.case_id for item in report.review_executions if item.verdict}
    for measurement in report.run.cases:
        if measurement.assessment is None or measurement.case.case_id in completed:
            continue
        validate_remaining_budget(report)
        prior_reservations = report.review_reservations
        reserved = report.model_copy(
            update={
                "review_reservations": (
                    *prior_reservations,
                    ReviewReservation(
                        case_id=measurement.case.case_id,
                        output_digest=measurement.output_digest,
                    ),
                ),
            }
        )
        reserved = update_review_progress(reserved).model_copy(
            update={"state": "reviewing"}
        )
        write_evaluation_yaml(output, reserved.model_dump(mode="json"))
        cancelled = None
        try:
            await checkpoint.save_review_request(
                measurement.case.case_id,
                measurement.output_digest,
                review_request_snapshot(measurement, reviewer),
            )
            execution = await run_review_agent(
                measurement,
                reviewer,
                invocation_budget=checkpoint.budget_for(
                    measurement.case.case_id, "review"
                ),
            )
        except ReviewExecutionCancelled as error:
            execution = error.execution
            cancelled = error
        try:
            report = update_review_progress(
                report.model_copy(
                    update={
                        "review_executions": (*report.review_executions, execution),
                        "review_reservations": prior_reservations,
                    }
                )
            )
            await checkpoint.save_review(
                execution, rubric_version=reviewer.validator_version or "unknown"
            )
            write_evaluation_yaml(output, report.model_dump(mode="json"))
        except (
            OSError,
            ValueError,
            yaml.YAMLError,
            AssessmentEvaluationCheckpointError,
        ) as error:
            if cancelled is not None:
                # The saved reservation covers unknown work if checkpointing fails.
                raise cancelled from error
            raise
        if cancelled is not None:
            raise cancelled
        if execution.failure:
            await checkpoint.save_summary(_summary_snapshot(report), complete=False)
            return report
        completed.add(measurement.case.case_id)
    report = update_review_progress(report)
    await checkpoint.save_summary(
        _summary_snapshot(report), complete=report.state == "complete"
    )
    write_evaluation_yaml(output, report.model_dump(mode="json"))
    return report


@click.command()
@click.option(
    "--live", is_flag=True, help="Allow live assessment and review model calls."
)
@click.option(
    "--resume", is_flag=True, help="Resume unfinished review from the --output report."
)
@click.option(
    "--calibrate-review",
    "calibration",
    is_flag=True,
    help="Run the v2 grader on prewritten controls. --configuration pins the reviewer.",
)
@click.option(
    "--validate-only",
    is_flag=True,
    help="Check fixtures, reference citations and run bounds without model calls.",
)
@click.option(
    "--case",
    "case_ids",
    multiple=True,
    help="Run only these case IDs; repeat to select several.",
)
@click.option("--configuration", type=click.Path(path_type=Path, dir_okay=False))
@click.option(
    "--prepared-inputs",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Verified span snapshots keyed by selected evidence case ID (JSON or YAML).",
)
@click.option(
    "--fixtures",
    type=click.Path(path_type=Path, dir_okay=False),
    default=lambda: BENCHMARKS_DIR / "fixtures.yaml",
    show_default="package benchmarks/fixtures.yaml",
)
@click.option(
    "--prices",
    type=click.Path(path_type=Path, dir_okay=False),
    default=lambda: BENCHMARKS_DIR / "prices.yaml",
    show_default="package benchmarks/prices.yaml",
)
@click.option(
    "--output",
    type=click.Path(path_type=Path, dir_okay=False),
    default=lambda: Path(__file__).resolve().parent / "results/evaluation.yaml",
    show_default="package results/evaluation.yaml",
)
@click.option(
    "--max-cases", type=int, default=DEFAULT_BUDGET.max_cases, show_default=True
)
@click.option(
    "--max-requests", type=int, default=DEFAULT_BUDGET.max_requests, show_default=True
)
@click.option(
    "--max-estimated-cost-usd",
    type=float,
    default=DEFAULT_BUDGET.max_estimated_cost_usd,
    show_default=True,
)
def main(
    live: bool,
    resume: bool,
    calibration: bool,
    validate_only: bool,
    case_ids: tuple[str, ...],
    configuration: Path | None,
    prepared_inputs: Path | None,
    fixtures: Path,
    prices: Path,
    output: Path,
    max_cases: int,
    max_requests: int,
    max_estimated_cost_usd: float,
) -> None:
    """Run bounded assessment and automated review with live opt-in."""
    _reject_conflicting_flags(
        live=live,
        resume=resume,
        calibration=calibration,
        validate_only=validate_only,
        case_ids=case_ids,
        prepared_inputs=prepared_inputs,
    )
    explicit = _explicit_options(click.get_current_context())
    ceilings = _Ceilings(
        max_cases=max_cases,
        max_requests=max_requests,
        max_estimated_cost_usd=max_estimated_cost_usd,
    )
    try:
        checkpoint = AssessmentEvaluationCheckpoint(asynccontextmanager(get_db))
        if resume:
            report = asyncio.run(resume_extraction(output, checkpoint=checkpoint))
        elif calibration:
            reviewer, token_prices, budget = _calibration_inputs(
                configuration, prices, ceilings, explicit
            )
            if "output" not in explicit:
                output = output.with_name("review-calibration.yaml")
            if validate_only:
                _, preflight = prepare_review_calibration(
                    reviewer, token_prices, budget
                )
                click.echo(
                    f"Validated {len(preflight.run.cases)} review controls; no model calls."
                )
                return
            report = asyncio.run(
                calibrate_review(
                    reviewer, token_prices, budget, output, checkpoint=checkpoint
                )
            )
        else:
            plan = plan_evaluation(
                _new_run_request(
                    fixtures=fixtures,
                    configuration=configuration,
                    prices=prices,
                    prepared_inputs=prepared_inputs,
                    case_ids=case_ids,
                    ceilings=ceilings,
                    explicit=explicit,
                )
            )
            if validate_only:
                click.echo(
                    f"Validated {len(plan.fixtures.cases)} cases and run bounds; no model calls."
                )
                return
            report = asyncio.run(
                evaluate_extraction(plan, output, checkpoint=checkpoint)
            )
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise click.UsageError(str(error)) from error
    _echo_summary(report, output)


class _Ceilings(TypedDict):
    max_cases: int
    max_requests: int
    max_estimated_cost_usd: float


def _reject_conflicting_flags(
    *,
    live: bool,
    resume: bool,
    calibration: bool,
    validate_only: bool,
    case_ids: tuple[str, ...],
    prepared_inputs: Path | None,
) -> None:
    if not live and not validate_only:
        raise click.UsageError("--live is required to allow model calls")
    if resume and (validate_only or case_ids):
        raise click.UsageError(
            "--resume reuses the full saved report; omit --case and --validate-only"
        )
    if live and validate_only:
        raise click.UsageError("Choose --live or --validate-only")
    if calibration and (resume or case_ids):
        raise click.UsageError(
            "Calibration uses all fixed controls. Resume with --resume."
        )
    if prepared_inputs is not None and (resume or calibration):
        raise click.UsageError("--prepared-inputs applies only to new span evaluations")


def _explicit_options(context: click.Context) -> frozenset[str]:
    """Name the options the user set rather than left at their defaults."""
    return frozenset(
        name
        for name in context.params
        if context.get_parameter_source(name) is not ParameterSource.DEFAULT
    )


def _load_prices(path: Path) -> TokenPrices:
    return TokenPrices.model_validate(load_yaml_mapping(path))


def _calibration_inputs(
    configuration: Path | None,
    prices: Path,
    ceilings: _Ceilings,
    explicit: frozenset[str],
) -> tuple[ModelConfiguration, TokenPrices, EvaluationBudget]:
    """Load the reviewer, prices and budget; the controls replace any fixtures."""
    if "fixtures" in explicit:
        raise ValueError("Calibration uses the packaged controls; omit --fixtures")
    if configuration is None:
        reviewer = review_configuration(candidate_configuration())
    else:
        selected, envelope = load_assessment_evaluation_configuration(configuration)
        reviewer = envelope.reviewer if envelope else selected
    return reviewer, _load_prices(prices), EvaluationBudget(**ceilings)


def _new_run_request(
    *,
    fixtures: Path,
    configuration: Path | None,
    prices: Path,
    prepared_inputs: Path | None,
    case_ids: tuple[str, ...],
    ceilings: _Ceilings,
    explicit: frozenset[str],
) -> EvaluationRequest:
    """Load the command's files into a request; an envelope pins cases and ceilings."""
    reviewed_fixtures = load_reviewed_fixtures(fixtures)
    assessment, envelope = (
        load_assessment_evaluation_configuration(configuration)
        if configuration
        else (candidate_configuration(), None)
    )
    if envelope is not None and (case_ids or explicit & ceilings.keys()):
        raise ValueError(
            "Envelope pins case selection and ceilings; omit their CLI overrides"
        )
    request = EvaluationRequest(
        fixtures=reviewed_fixtures,
        assessment=assessment,
        prices=_load_prices(prices),
        envelope=envelope,
        case_ids=case_ids,
        prepared_source=(
            source_document(prepared_inputs) if prepared_inputs is not None else None
        ),
        source_documents=_source_documents(fixtures, prices, configuration),
    )
    return request if envelope is not None else replace(request, **ceilings)


def _source_documents(
    fixtures: Path, prices: Path, configuration: Path | None
) -> dict[str, SourceDocumentSnapshot]:
    """Freeze the command's input files, and the fixtures' review file if present."""
    paths = {"fixtures": fixtures, "prices": prices}
    if configuration is not None:
        paths["configuration"] = configuration
    fixture_review = fixtures.with_name(f"{fixtures.stem}-review.json")
    if fixture_review.is_file():
        paths["fixture_review"] = fixture_review
    return {name: source_document(path) for name, path in paths.items()}


def _summary_snapshot(report: ExtractionReport) -> dict:
    return report.summary.model_dump(mode="json") if report.summary else {}


def _echo_summary(report: ExtractionReport, output: Path) -> None:
    summary = report.summary
    if summary is None:
        raise ValueError("Report has no summary")
    claims = summary.supported_claim_accuracy
    qualifiers = summary.qualifier_preservation
    gaps = summary.missed_material_gaps
    cost = summary.estimated_cost_usd
    cost_text = (
        f"${cost:.6f}"
        if cost is not None
        else f"unknown (known subtotal ${summary.known_cost_subtotal_usd:.6f})"
    )
    structured = summary.finding_and_answer_review
    accuracy = (
        f"supported findings {structured.supported_findings}/{structured.findings}"
        if structured is not None
        else f"supported claims {claims.supported}/{claims.reviewed}"
    )
    click.echo(
        f"Recorded {len(report.run.cases)} cases; state {report.state}; "
        f"{accuracy}; "
        f"qualifiers {qualifiers.preserved}/{qualifiers.required}; "
        f"missed gaps {gaps.missed}/{gaps.required}; "
        f"status errors {summary.status_errors}; "
        f"assessment failures {summary.execution_failures}; "
        f"review failures {summary.review_failures}; cost {cost_text}: {output}"
    )
    controls = summary.review_calibration
    if controls is not None:
        matched = sum(item.matched is True for item in controls.values())
        click.echo(
            f"Matched review controls {matched}/{len(controls)}. See review_calibration in the report."
        )


if __name__ == "__main__":
    main()
