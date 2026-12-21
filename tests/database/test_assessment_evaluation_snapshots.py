"""Committed assessment evaluation checkpoints in an isolated PostgreSQL schema."""

import asyncio

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import get_args
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from evaluation.sec_extraction.checkpoint import AssessmentEvaluationCheckpoint
from evaluation.sec_extraction.frozen_run import SourceDocumentSnapshot
from evaluation.sec_extraction.checkpoint_contract import (
    AssessmentEvaluationCheckpointError,
)
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    review_configuration,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import (
    CaseMeasurement,
    CaseReview,
    EvaluationBudget,
    ReviewExecution,
)
from evaluation.sec_extraction.fixtures import (
    resolve_reference,
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.reviewer import (
    review_request_snapshot,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionFailure,
    QuestionModelAttempt,
)
from app.config.strict_yaml_loader import load_yaml_mapping
from app.domain.contract_types import canonical_content_digest
from app.services.research_jobs.question_assessment import visible_request
from evaluation.common import provenance
from evaluation.sec_extraction import frozen_run
from sec_extraction_test_fixtures import word_span_inputs


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_committed_assessment_run_cases_review_and_summary_survive_fresh_sessions(
    get_session,
):
    benchmarks = (
        Path(__file__).resolve().parents[2] / "src/evaluation/sec_extraction/benchmarks"
    )
    fixtures = load_reviewed_fixtures(benchmarks / "fixtures.yaml")
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    assessment = candidate_configuration()
    reviewer = review_configuration(assessment)
    prices = TokenPrices.model_validate(load_yaml_mapping(benchmarks / "prices.yaml"))
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    checkpoint = AssessmentEvaluationCheckpoint(sessions)
    case = fixtures.cases[0]
    question_input = case.question_input()
    measurement = CaseMeasurement(
        case=case,
        input=question_input,
        assessment=resolve_reference(question_input, case.reference_proposal),
        elapsed_ms=1.5,
    )
    now = datetime.now(timezone.utc)
    attempt = QuestionModelAttempt(
        attempt_id=uuid4(),
        model_request_number=1,
        request_number=1,
        provider_retry_number=0,
        outcome="response",
        started_at=now,
        completed_at=now,
        provider_latency_ms=2,
        usage=None,
    )
    review = ReviewExecution(
        case_id=case.case_id,
        output_digest=measurement.output_digest,
        verdict=CaseReview(
            case_id=case.case_id,
            output_digest=measurement.output_digest,
            claims=(),
            qualifiers_preserved={},
            gaps_identified={},
            notes="No selected evidence or factual claims.",
        ),
        attempts=(attempt,),
        started_at=now,
        completed_at=now,
        elapsed_ms=2,
        provider_retry_count=0,
        output_retry_count=0,
        provider_capacity_wait_ms=0,
    )

    run_id = await checkpoint.create_run(
        fixtures,
        assessment,
        reviewer,
        prices,
        EvaluationBudget(max_cases=1, max_requests=6, max_estimated_cost_usd=1),
        source_documents={
            "fixture": SourceDocumentSnapshot(
                text="frozen text", sha256=sha256(b"frozen text").hexdigest()
            )
        },
        prepared_inputs=word_span_inputs(fixtures),
    )
    pending = await checkpoint.load(run_id)
    assert pending is not None
    assert pending.run.status == "running"
    assert pending.cases[0].status == "pending"
    assert pending.run.snapshot["benchmark"]["cases"][0]["case_id"] == case.case_id
    assert (
        pending.cases[0]
        .snapshot["model_visible_request"]["prompt"]
        .startswith(assessment.prompt)
    )
    assert pending.cases[0].snapshot["model_visible_request"]["instructions"] == (
        assessment.instructions
    )

    saved_run = checkpoint.bind(run_id)
    await saved_run.save_case(measurement)
    request = review_request_snapshot(measurement, reviewer)
    await saved_run.save_review_request(
        case.case_id, measurement.output_digest, request
    )
    wrong_review = review.model_copy(update={"output_digest": "b" * 64})
    with pytest.raises(AssessmentEvaluationCheckpointError, match="review") as error:
        await saved_run.save_review(
            wrong_review, rubric_version="extraction-review-rubric/v1"
        )
    assert isinstance(error.value.__cause__, ValueError)
    failed_review = review.model_copy(
        update={
            "verdict": None,
            "attempts": (),
            "failure": QuestionExecutionFailure(
                failure_type="provider_failure",
                error_type="ReviewUnavailable",
                message="Review did not dispatch.",
                started_at=now,
                completed_at=now,
                provider_retry_count=0,
                output_retry_count=0,
                provider_latency_ms=0,
                attempts=(),
            ),
        }
    )
    await saved_run.save_review(
        failed_review, rubric_version="extraction-review-rubric/v1"
    )
    review_budget = saved_run.budget_for(case.case_id, "review")
    reservation = await review_budget.reserve_request(
        input_tokens=100, output_tokens=100
    )
    observed = attempt.model_copy(update={"attempt_id": reservation.reservation_id})
    await review_budget.observe((observed,))
    review = review.model_copy(update={"attempts": (observed,)})
    await saved_run.save_review(review, rubric_version="extraction-review-rubric/v1")
    with pytest.raises(AssessmentEvaluationCheckpointError) as completed_review:
        await saved_run.budget_for(case.case_id, "review").reserve_request(
            input_tokens=100, output_tokens=100
        )
    assert "Completed evaluation review" in str(completed_review.value.__cause__)
    await saved_run.save_summary({"reviewed": 1, "unknown_usage": None}, complete=True)

    saved = await checkpoint.load(run_id)
    assert saved is not None
    assert saved.run.status == "complete"
    assert saved.cases[0].snapshot["measurement"] == measurement.model_dump(mode="json")
    assert (
        saved.cases[0].snapshot["model_visible_request"]
        == (pending.cases[0].snapshot["model_visible_request"])
    )
    assert saved.reviews[0].status == "failed"
    assert saved.reviews[1].output_digest == measurement.output_digest
    assert saved.cases[0].snapshot["review_request"] == request
    assert saved.reviews[1].snapshot == review.model_dump(mode="json")
    assert saved.attempts[0].snapshot["observation"] == observed.model_dump(mode="json")
    assert saved.summary.snapshot == {"reviewed": 1, "unknown_usage": None}


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_created_run_keeps_its_pinned_snapshot_and_opens_for_every_purpose(
    get_session, monkeypatch
):
    benchmarks = (
        Path(__file__).resolve().parents[2] / "src/evaluation/sec_extraction/benchmarks"
    )
    fixtures = load_reviewed_fixtures(benchmarks / "fixtures.yaml")
    assessment = candidate_configuration()
    reviewer = review_configuration(assessment)
    prices = TokenPrices.model_validate(load_yaml_mapping(benchmarks / "prices.yaml"))
    budget = EvaluationBudget(max_cases=9, max_requests=54, max_estimated_cost_usd=1)
    source = SourceDocumentSnapshot(
        path="fixtures.yaml", text="frozen", sha256=sha256(b"frozen").hexdigest()
    )
    prepared = word_span_inputs(fixtures)
    rerun = {"parent_run_id": str(uuid4()), "method_version": "saved-rerun/v1"}
    monkeypatch.setenv("GIT_COMMIT_SHA", "pinned-revision")
    checkpoint = AssessmentEvaluationCheckpoint(
        async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    )

    plain_id = await checkpoint.create_run(
        fixtures,
        assessment,
        reviewer,
        prices,
        budget,
        source_documents={"fixtures": source},
        prepared_inputs=prepared,
    )
    rerun_id = await checkpoint.create_run(
        fixtures,
        assessment,
        reviewer,
        prices,
        budget,
        source_documents={"fixtures": source},
        prepared_inputs=prepared,
        rerun_provenance=rerun,
    )
    plain = await checkpoint.load(plain_id)
    linked = await checkpoint.load(rerun_id)

    expected_run = {
        "assessment_configuration": assessment.model_dump(mode="json"),
        "review_configuration": reviewer.model_dump(mode="json"),
        "envelope": None,
        "benchmark": fixtures.model_dump(mode="json"),
        "prices": prices.model_dump(mode="json"),
        "budget": budget.model_dump(mode="json"),
        "source_documents": {"fixtures": source.model_dump(mode="json")},
        "packages": provenance.runtime_packages(),
        "code_revision": "pinned-revision",
        "unknowns": {
            "actual_provider_usage": None,
            "provider_model_revision": None,
            "unobserved_provider_work": None,
        },
    }
    assert plain.run.snapshot == expected_run
    assert linked.run.snapshot == {**expected_run, "rerun": rerun}
    for row, case in zip(plain.cases, fixtures.cases, strict=True):
        question_input = case.question_input()
        request = (
            visible_request.model_visible_request(
                context=question_input.context,
                configuration=assessment,
                prepared=prepared[case.case_id],
            ).snapshot()
            if question_input.evidence
            else None
        )
        assert row.snapshot == {
            "label": case.model_dump(mode="json"),
            "input": question_input.model_dump(mode="json"),
            "model_visible_request": request,
            "measurement": None,
        }
        assert row.input_digest == canonical_content_digest(
            request if request is not None else question_input.model_dump(mode="json")
        )
    for saved in (plain, linked):
        snapshot = frozen_run.RunSnapshot.model_validate(saved.run.snapshot)
        assert snapshot.model_dump(mode="json") == saved.run.snapshot
        for purpose in get_args(frozen_run.Purpose):
            opened = frozen_run.open_frozen_run(saved, purpose=purpose)
            assert opened.snapshot == snapshot
            assert [case.fixture for case in opened.cases] == list(fixtures.cases)


def test_source_document_snapshot_rejects_changed_text():
    with pytest.raises(ValueError, match="checksum differs"):
        SourceDocumentSnapshot(text="changed", sha256=sha256(b"original").hexdigest())


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_reservation_survives_restart_and_fences_competing_invocation(
    get_session,
):
    benchmarks = (
        Path(__file__).resolve().parents[2] / "src/evaluation/sec_extraction/benchmarks"
    )
    fixtures = load_reviewed_fixtures(benchmarks / "fixtures.yaml")
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    assessment = candidate_configuration()
    prices = TokenPrices.model_validate(load_yaml_mapping(benchmarks / "prices.yaml"))
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    checkpoint = AssessmentEvaluationCheckpoint(sessions)
    run_id = await checkpoint.create_run(
        fixtures,
        assessment,
        review_configuration(assessment),
        prices,
        EvaluationBudget(max_cases=1, max_requests=6, max_estimated_cost_usd=1),
        prepared_inputs=word_span_inputs(fixtures),
    )
    case_id = fixtures.cases[0].case_id
    saved_run = checkpoint.bind(run_id)
    first_owner = saved_run.budget_for(case_id, "assessment")
    competing_owner = saved_run.budget_for(case_id, "assessment")
    results = await asyncio.gather(
        first_owner.reserve_request(input_tokens=100, output_tokens=200),
        competing_owner.reserve_request(input_tokens=100, output_tokens=200),
        return_exceptions=True,
    )
    reservations = [item for item in results if not isinstance(item, BaseException)]
    failures = [item for item in results if isinstance(item, BaseException)]
    assert len(reservations) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], AssessmentEvaluationCheckpointError)
    reservation = reservations[0]
    active_owner = first_owner if results[0] is reservation else competing_owner

    restarted = AssessmentEvaluationCheckpoint(sessions)
    competing = restarted.bind(run_id).budget_for(case_id, "assessment")
    with pytest.raises(AssessmentEvaluationCheckpointError) as error:
        await competing.reserve_request(input_tokens=100, output_tokens=200)

    saved = await restarted.load(run_id)
    assert saved is not None
    assert isinstance(error.value.__cause__, ValueError)
    assert saved.attempts[0].invocation_id == reservation.reservation_id
    assert saved.attempts[0].outcome == "reserved"
    assert saved.attempts[0].snapshot["reservation"]["actual_output_tokens"] is None

    now = datetime.now(timezone.utc)
    observed = QuestionModelAttempt(
        attempt_id=reservation.reservation_id,
        model_request_number=1,
        request_number=1,
        provider_retry_number=0,
        outcome="response",
        started_at=now,
        completed_at=now,
        provider_latency_ms=1,
    )
    await active_owner.observe((observed,))
    reloaded = await restarted.load(run_id)
    assert reloaded is not None
    assert reloaded.attempts[0].outcome == "response"
    assert reloaded.attempts[0].snapshot["observation"] == observed.model_dump(
        mode="json"
    )

    # Unreported output stays charged at its 200-token reservation: $1.00005.
    overrun = await active_owner.reconcile_request(
        reservation.reservation_id, input_tokens=9_999_500, output_tokens=None
    )
    assert overrun == "Provider-reported usage exceeded the evaluation cost ceiling"
    with pytest.raises(AssessmentEvaluationCheckpointError) as exhausted:
        await active_owner.reserve_request(input_tokens=0, output_tokens=1)
    assert str(exhausted.value.__cause__) == "Evaluation cost ceiling is exhausted"
