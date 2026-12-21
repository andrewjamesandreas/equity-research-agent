"""Complete denominators and compatibility checks at the saved comparison boundary."""

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pytest
from click.testing import CliRunner

from evaluation.sec_extraction import cli
from evaluation.sec_extraction.comparison import (
    compare_saved_runs,
)
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    review_configuration,
)
from sec_extraction_test_fixtures import saved_v1_reviewer
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import (
    CaseMeasurement,
    CaseReview,
    EvaluationBudget,
    ReviewExecution,
)
from evaluation.sec_extraction.frozen_run import RunSnapshot
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from evaluation.sec_extraction.fixtures import (
    ReviewedFixtureSet,
    load_reviewed_fixtures,
    resolve_reference,
)
from app.services.research_jobs.question_assessment.contracts import (
    assess_empty_evidence,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionFailure,
    QuestionModelAttempt,
    StructuredResponseObservation,
)
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation
from database.documents.assessment_evaluation_models import (
    AssessmentEvaluationRun,
    AssessmentEvaluationCase,
    AssessmentEvaluationAttempt,
    AssessmentEvaluationReview,
)


def _saved_run():
    fixtures = load_reviewed_fixtures(
        Path(__file__).parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    )
    fixtures = fixtures.model_copy(
        update={"cases": tuple(fixtures.cases[index] for index in (0, 1, 3, 2))}
    )
    assessment = candidate_configuration()
    reviewer = saved_v1_reviewer(assessment)
    run = AssessmentEvaluationRun(
        id=uuid4(),
        benchmark_id=fixtures.fixture_id,
        benchmark_digest=fixtures.digest,
        configuration_digest=assessment.content_digest,
        status="reviewing",
        method_version="assessment-evaluation/v1",
        snapshot=RunSnapshot(
            assessment_configuration=assessment,
            review_configuration=reviewer,
            envelope=None,
            benchmark=fixtures,
            prices=TokenPrices(
                input_per_million=1,
                output_per_million=2,
                source="test",
                checked_on="2026-11-16",
            ),
            budget=EvaluationBudget(
                max_cases=4, max_requests=20, max_estimated_cost_usd=1
            ),
            source_documents={},
            packages={},
            code_revision=None,
        ).model_dump(mode="json"),
    )
    cases, attempts, reviews = [], [], []
    now = datetime.now(timezone.utc)
    for index, label in enumerate(fixtures.cases):
        source = label.question_input()
        measurement = None
        if index < 3:
            failure = (
                QuestionExecutionFailure(
                    failure_type="malformed_output",
                    error_type="InvalidCitation",
                    message="No valid citation after correction.",
                    started_at=now,
                    completed_at=now,
                    provider_retry_count=0,
                    output_retry_count=1,
                    provider_latency_ms=2,
                    attempts=(),
                )
                if index == 1
                else None
            )
            assessment = (
                None
                if failure
                else resolve_reference(source, label.reference_proposal)
                if source.evidence
                else assess_empty_evidence(source)
            )
            measurement = CaseMeasurement(
                case=label,
                input=source,
                assessment=assessment,
                failure=failure,
                elapsed_ms=8,
            )
        input_snapshot = source.model_dump(mode="json")
        row = AssessmentEvaluationCase(
            id=uuid4(),
            case_id=label.case_id,
            case_order=index,
            input_digest=sha256(
                json.dumps(
                    input_snapshot,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode()
            ).hexdigest(),
            output_digest=measurement.output_digest if measurement else None,
            status="pending"
            if measurement is None
            else "failed"
            if measurement.failure
            else "completed",
            snapshot={
                "label": label.model_dump(mode="json"),
                "input": input_snapshot,
                "model_visible_request": None,
                "measurement": measurement.model_dump(mode="json")
                if measurement
                else None,
            },
        )
        cases.append(row)
        if index in (0, 1):
            attempt = QuestionModelAttempt(
                attempt_id=uuid4(),
                model_request_number=1,
                request_number=1,
                provider_retry_number=0,
                outcome="response",
                started_at=now,
                completed_at=now,
                provider_latency_ms=2,
                provider_capacity_wait_ms=1,
                usage={"input_tokens": 10, "output_tokens": 5} if index == 0 else None,
                structured_response=StructuredResponseObservation(
                    arguments="{}",
                    issue_type="citation" if index == 1 else None,
                    issue_code="ambiguous_excerpt" if index == 1 else None,
                    feedback="Ambiguous citation" if index == 1 else None,
                ),
            )
            attempts.append(
                AssessmentEvaluationAttempt(
                    case_record_id=row.id,
                    phase="assessment",
                    attempt_order=1,
                    invocation_id=attempt.attempt_id,
                    outcome="response",
                    snapshot={"observation": attempt.model_dump(mode="json")},
                )
            )
        if index == 0:
            verdict = CaseReview(
                case_id=label.case_id,
                output_digest=measurement.output_digest,
                claims=({"statement": "Revenue increased.", "supported": True},),
                qualifiers_preserved={key: True for key in label.required_qualifiers},
                gaps_identified={key: True for key in label.material_gaps},
                notes="Saved semantic judgment.",
            )
            execution = ReviewExecution(
                case_id=label.case_id,
                output_digest=measurement.output_digest,
                verdict=verdict,
                started_at=now,
                completed_at=now,
                elapsed_ms=4,
                provider_retry_count=0,
                output_retry_count=0,
                provider_capacity_wait_ms=0,
            )
            reviews.append(
                AssessmentEvaluationReview(
                    case_record_id=row.id,
                    review_order=1,
                    output_digest=measurement.output_digest,
                    rubric_version=reviewer.validator_version,
                    status="completed",
                    snapshot=execution.model_dump(mode="json"),
                )
            )
        if index == 2:
            failure = QuestionExecutionFailure(
                failure_type="provider_failure",
                error_type="ReviewUnavailable",
                message="Review was interrupted.",
                started_at=now,
                completed_at=now,
                provider_retry_count=0,
                output_retry_count=0,
                provider_latency_ms=0,
                attempts=(),
            )
            execution = ReviewExecution(
                case_id=label.case_id,
                output_digest=measurement.output_digest,
                failure=failure,
                started_at=now,
                completed_at=now,
                elapsed_ms=4,
                provider_retry_count=0,
                output_retry_count=0,
                provider_capacity_wait_ms=0,
            )
            reviews.append(
                AssessmentEvaluationReview(
                    case_record_id=row.id,
                    review_order=1,
                    output_digest=measurement.output_digest,
                    rubric_version=reviewer.validator_version,
                    status="failed",
                    snapshot=execution.model_dump(mode="json"),
                )
            )
    return SavedAssessmentEvaluation(
        run, tuple(cases), tuple(attempts), tuple(reviews), None
    )


def test_paired_v2_comparison_keeps_details_when_other_reviews_are_incomplete():
    saved = _saved_run()
    config = review_configuration(candidate_configuration())
    saved.run.snapshot = {
        **saved.run.snapshot,
        "review_configuration": config.model_dump(mode="json"),
    }
    measurement = CaseMeasurement.model_validate(saved.cases[0].snapshot["measurement"])
    finding = measurement.assessment.findings[0]
    for review in saved.reviews:
        review.rubric_version = config.validator_version
    first = saved.reviews[0]
    first.snapshot = deepcopy(first.snapshot)
    first.snapshot["verdict"]["claims"] = []
    first.snapshot["verdict"]["finding_and_answer"] = {
        "findings": [
            {
                "finding_id": str(finding.finding_id),
                "support": "supported",
                "evidence_excerpt_ids": [
                    str(passage_id) for passage_id in finding.passage_ids
                ],
                "unrelated_excerpt_ids": [],
                "direction": "not_applicable",
                "delta": "not_applicable",
                "reason": "Cited disclosure supports the finding.",
            }
        ],
        "answer": {"coverage": "complete", "issues": [], "reason": "Supported."},
    }

    report = compare_saved_runs(saved, deepcopy(saved))

    first_pair = report["pairs"][0]["first"]
    assert first_pair["finding_and_answer"]["findings"][0]["support"] == "supported"
    assert first_pair["semantic"]["supported_claims"] is None
    assert report["runs"][0]["summary"]["reviewed"] == 1


def test_paired_saved_v1_run_comparison_keeps_failures_unknown_usage_and_abstentions(
    monkeypatch,
):
    first = _saved_run()
    second = deepcopy(first)
    second.run.id = uuid4()
    changed = candidate_configuration().model_dump(exclude={"content_digest"})
    changed["instructions"] = "Answer from the cited spans only."
    changed_assessment = AssessmentConfiguration.model_validate(changed)
    second.run.configuration_digest = changed_assessment.content_digest
    second.run.snapshot = {
        **second.run.snapshot,
        "assessment_configuration": changed_assessment.model_dump(mode="json"),
    }

    async def load(run_id):
        return first if run_id == first.run.id else second

    monkeypatch.setattr(cli, "_load", load)

    result = CliRunner().invoke(
        cli.main,
        ["compare", str(first.run.id), str(second.run.id), "--format", "json"],
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["paired_denominator"] == 4
    assert len(report["pairs"]) == 4
    summary = report["runs"][0]["summary"]
    assert summary["selected_cases"] == 4
    assert summary["execution_failures"] == 1
    assert summary["completed"] == 2
    assert summary["unmeasured"] == 1
    assert summary["abstentions"] == 1
    assert summary["reviewed"] == 1
    assert summary["reviewer_failures"] == 1
    assert summary["mechanics"]["ambiguity"]["known_sum"] == 1
    assert summary["semantic"]["supported_claims"] == {
        "known_sum": 1,
        "known_cases": 1,
        "unknown_cases": 3,
    }
    assert summary["cost_time"]["unknown_usage_requests"]["known_sum"] == 1
    assert summary["cost_time"]["unrecorded_invocations"]["known_sum"] == 2
    assert report["pairs"][1]["first"]["cost_time"]["estimated_cost_usd"] is None
    assert report["pairs"][0]["first"]["cost_time"]["known_cost_usd"] == pytest.approx(
        0.00002
    )
    assert report["pairs"][0]["first"]["cost_time"]["estimated_cost_usd"] is None
    assert summary["cost_time"]["preparation_ms"]["unknown_cases"] == 4
    assert report["configuration_differences"]["assessment_configuration"][
        "second"
    ] == changed_assessment.model_dump(mode="json")
    assert report["runs"][0]["breakdown"]["forms"]["10-K"]["selected_cases"] == 3


def test_mismatched_frozen_benchmark_requires_explicit_non_paired_comparison():
    first = _saved_run()
    second = deepcopy(first)
    benchmark = deepcopy(second.run.snapshot["benchmark"])
    benchmark["review_identity"] = "Different label review"
    second.run.snapshot = {**second.run.snapshot, "benchmark": benchmark}
    fixtures = ReviewedFixtureSet.model_validate(benchmark)
    second.run.benchmark_digest = fixtures.digest

    with pytest.raises(ValueError, match="identical frozen inputs"):
        compare_saved_runs(first, second)
    result = compare_saved_runs(first, second, mode="non_paired")

    assert result["compatible"] is False
    assert result["mode"] == "non_paired"
    assert result["paired_denominator"] is None
    assert result["pairs"] == []
    assert [run["summary"]["selected_cases"] for run in result["runs"]] == [4, 4]


def test_failed_execution_without_attempt_trace_preserves_unknown_provider_work():
    saved = _saved_run()
    failure_case = saved.cases[1]
    saved = SavedAssessmentEvaluation(
        saved.run,
        saved.cases,
        tuple(row for row in saved.attempts if row.case_record_id != failure_case.id),
        saved.reviews,
        saved.summary,
    )

    result = compare_saved_runs(saved, saved)

    usage = result["pairs"][1]["first"]["cost_time"]
    assert usage["known_cost_usd"] == 0
    assert usage["estimated_cost_usd"] is None
    assert usage["unrecorded_invocations"] == 1
    assert usage["request_count_complete"] is False
    assert usage["usage_complete"] is False
    assert usage["timing_complete"] is False


def test_zero_token_count_is_not_reported_usage_or_charged_as_known():
    saved = _saved_run()
    attempt_row = saved.attempts[0]
    observation = deepcopy(attempt_row.snapshot["observation"])
    observation["usage"] = {"input_tokens": 0, "output_tokens": 5}
    attempt_row.snapshot = {"observation": observation}

    result = compare_saved_runs(saved, saved)

    usage = result["pairs"][0]["first"]["cost_time"]
    assert usage["unknown_usage_requests"] == 1
    assert usage["usage_complete"] is False
    assert usage["known_input_tokens"] == 0
    assert usage["known_output_tokens"] == 5
    assert usage["known_cost_usd"] == pytest.approx(0.00001)
