"""Bounded automated review through invocation and persisted-report seams."""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from click.testing import CliRunner
from sec_extraction_test_fixtures import (
    evaluation_plan,
    isolated_question_provider,
    reference_span_proposal,
    saved_v1_reviewer,
    supported_finding_review,
    word_span_inputs,
)

from app.agents.settings import AGENT_REGISTRY
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    review_configuration,
)
from evaluation.sec_extraction.checkpoint_contract import OfflineRunCheckpoint
from evaluation.sec_extraction.measure import measure_extraction as measure_with_inputs
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import CaseReview, ExtractionReport
from evaluation.sec_extraction.review_verdicts import ClaimReview
from evaluation.sec_extraction.summary import summarize_extraction
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from evaluation.common.output import (
    write_evaluation_yaml,
)
from evaluation.sec_extraction.recovery import (
    update_review_progress,
)
from evaluation.sec_extraction.review_contract import finding_review_agent
from evaluation.sec_extraction.reviewer import (
    run_review_agent,
)
from evaluation.sec_extraction.run import (
    evaluate_extraction as evaluate_with_inputs,
)
from evaluation.sec_extraction import (
    run as evaluation_cli,
)
from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from app.config.strict_yaml_loader import load_yaml_mapping


async def evaluate_extraction(
    fixtures, configuration, prices, output, *, checkpoint=None, **request
):
    request.setdefault("prepared_inputs", word_span_inputs(fixtures))
    plan = evaluation_plan(fixtures, configuration, prices, **request)
    return await evaluate_with_inputs(plan, output, checkpoint=checkpoint)


async def measure_extraction(fixtures, configuration, prices, *, mode, **request):
    request.setdefault("prepared_inputs", word_span_inputs(fixtures))
    plan = evaluation_plan(fixtures, configuration, prices, **request)
    return await measure_with_inputs(plan, mode=mode, checkpoint=OfflineRunCheckpoint())


FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures/sec_extraction/fixtures.yaml"
)


@pytest.mark.parametrize("checkpoint_failure", [False, True])
async def test_cancelled_review_keeps_completed_cases_and_interrupted_attempt_for_resume(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    tmp_path,
    monkeypatch,
    checkpoint_failure,
):
    fixtures, configuration, prices = evaluation_inputs
    # One completed review and one interrupted review exercise both recovery paths.
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})
    output = tmp_path / "report.yaml"
    replace = Path.replace

    def fail_cancelled_checkpoint(path, target):
        payload = load_yaml_mapping(path)
        if any(
            execution["failure"] and execution["failure"]["failure_type"] == "cancelled"
            for execution in payload["review_executions"]
        ):
            raise OSError("Interrupted checkpoint replacement failed")
        return replace(path, target)

    async def interrupt(messages, info):
        data = input_data(messages)
        if case_id_of(data) == fixtures.cases[1].case_id:
            saved = ExtractionReport.model_validate(load_yaml_mapping(output))
            assert saved.review.cases[0].finding_and_answer is not None
            raise asyncio.CancelledError()
        return model_response(info, supported_finding_review(data))

    with (
        monkeypatch.context() as patch,
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(interrupt)),
        pytest.raises(asyncio.CancelledError) as cancellation,
    ):
        if checkpoint_failure:
            patch.setattr(Path, "replace", fail_cancelled_checkpoint)
        await evaluate_extraction(fixtures, configuration, prices, output)

    saved = ExtractionReport.model_validate(load_yaml_mapping(output))
    if checkpoint_failure:
        assert isinstance(cancellation.value.__cause__, OSError)
        assert saved.state == "reviewing"
        assert len(saved.review_executions) == 1
        assert len(saved.review_reservations) == 1
    else:
        assert saved.state == "review_incomplete"
        assert saved.review_executions[1].failure.failure_type == "cancelled"
        assert saved.review_executions[1].attempts[0].outcome == "interrupted"
        assert saved.review_reservations == ()

    def complete(messages, info):
        assert case_id_of(input_data(messages)) != fixtures.cases[0].case_id
        return model_response(info, supported_finding_review(input_data(messages)))

    def unexpected(messages, info):
        pytest.fail("Resume dispatched an assessment")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(complete)),
    ):
        recovered = await evaluation_cli.resume_extraction(output)

    assert recovered.state == "complete"
    assert recovered.summary.review_complete is True
    assert recovered.summary.estimated_cost_usd is None
    assert recovered.summary.known_cost_subtotal_usd == pytest.approx(0.00008)
    assert recovered.summary.budget_accounted_cost_usd == pytest.approx(0.00368)
    assert recovered.summary.retries.requests == (4 if checkpoint_failure else 5)
    assert recovered.summary.budget_accounted_requests == (
        7 if checkpoint_failure else 5
    )


@pytest.mark.parametrize("ceiling", ["requests", "unknown_cost"])
async def test_repeated_resume_retains_attempts_and_rejects_exhausted_original_budget(
    question_provider_redis, evaluation_inputs, assess_references, tmp_path, ceiling
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    output = tmp_path / "report.yaml"
    review_requests = 0

    def fail_review(messages, info):
        nonlocal review_requests
        review_requests += 1
        if ceiling == "unknown_cost":
            raise ModelHTTPError(400, model_name="gpt-6-luna")
        proposal = supported_finding_review(input_data(messages))
        proposal["qualifiers"] = []
        return model_response(info, proposal)

    bounds = (
        {"max_requests": 7}
        if ceiling == "requests"
        else {"max_estimated_cost_usd": 0.0091}
    )
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(fail_review)),
    ):
        await evaluate_extraction(fixtures, configuration, prices, output, **bounds)
        retried = await evaluation_cli.resume_extraction(output)

    assert len(retried.review_executions) == 2
    assert retried.summary.review_failures == 2
    assert retried.summary.retries.requests == (5 if ceiling == "requests" else 3)
    assert retried.summary.estimated_cost_usd == (
        pytest.approx(0.0001) if ceiling == "requests" else None
    )
    assert retried.summary.budget_accounted_cost_usd == (
        pytest.approx(0.0001) if ceiling == "requests" else pytest.approx(0.00722)
    )
    saved_bytes = output.read_bytes()
    dispatched = review_requests

    def unexpected(messages, info):
        pytest.fail("Exhausted resume dispatched a model")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(unexpected)),
        pytest.raises(ValueError, match="original .* ceiling"),
    ):
        await evaluation_cli.resume_extraction(output)

    assert output.read_bytes() == saved_bytes
    assert review_requests == dispatched
    assert list(tmp_path.iterdir()) == [output]


@pytest.fixture(scope="module")
async def interrupted_report_template(
    evaluation_inputs, assess_references, tmp_path_factory
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})
    output = tmp_path_factory.mktemp("interrupted-extraction") / "report.yaml"

    def review_response(messages, info):
        data = input_data(messages)
        if case_id_of(data) == fixtures.cases[1].case_id:
            raise ModelHTTPError(400, model_name="gpt-6-luna")
        return model_response(info, supported_finding_review(data))

    with (
        isolated_question_provider(),
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        report = await evaluate_extraction(fixtures, configuration, prices, output)
    # Share only immutable serialized state, never a mutable report or mapping.
    return output.read_bytes(), report.model_dump_json()


@pytest.fixture
def interrupted_report(interrupted_report_template, tmp_path):
    saved_bytes, _ = interrupted_report_template
    output = tmp_path / "report.yaml"
    output.write_bytes(saved_bytes)
    return output


def test_interrupted_report_copy_matches_real_workflow_and_is_isolated(
    interrupted_report_template, interrupted_report, tmp_path
):
    saved_bytes, source_json = interrupted_report_template
    recovered = ExtractionReport.model_validate(load_yaml_mapping(interrupted_report))
    assert recovered.model_dump_json() == source_json
    assert recovered.state == "review_incomplete"
    assert [item.case.case_id for item in recovered.run.cases] == [
        "supported",
        "partial",
    ]
    assert len(recovered.review_executions) == 2
    assert recovered.review_executions[0].verdict is not None
    assert recovered.review_executions[0].verdict.finding_and_answer is not None
    assert recovered.review_executions[1].failure is not None
    assert recovered.review_executions[1].failure.failure_type == "provider_failure"
    assert recovered.summary is not None
    assert recovered.summary.known_cost_subtotal_usd == pytest.approx(0.00006)
    assert recovered.budget is not None
    assert recovered.budget.max_requests == 54
    assert recovered.review_reservations == ()

    # A corruption case may replace its own file without changing another copy.
    independent = tmp_path / "independent.yaml"
    independent.write_bytes(saved_bytes)
    interrupted_report.write_text("corrupted: true\n", encoding="utf-8")
    assert independent.read_bytes() == saved_bytes
    assert ExtractionReport.model_validate(load_yaml_mapping(independent)) == recovered


@pytest.mark.parametrize("review_finished", [True, False])
async def test_saved_v1_report_loads_without_requests_and_unfinished_v1_review_is_refused(
    question_provider_redis, interrupted_report_template, tmp_path, review_finished
):
    _, source_json = interrupted_report_template
    saved = as_saved_v1_report(
        ExtractionReport.model_validate_json(source_json), finish=review_finished
    )
    output = tmp_path / "report.yaml"
    write_evaluation_yaml(output, saved.model_dump(mode="json"))
    saved_bytes = output.read_bytes()
    claims = sum(len(item.assessment.findings) for item in saved.run.cases)

    def unexpected(messages, info):
        pytest.fail("A saved v1 report dispatched a model")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(unexpected)),
    ):
        if review_finished:
            recovered = await evaluation_cli.resume_extraction(output)
        else:
            with pytest.raises(ValueError, match="v1 grader is retired"):
                await evaluation_cli.resume_extraction(output)

    assert output.read_bytes() == saved_bytes
    if review_finished:
        assert recovered.state == "complete"
        assert recovered.review_configuration == saved.review_configuration
        assert recovered.summary.supported_claim_accuracy.model_dump() == {
            "supported": claims,
            "reviewed": claims,
            "rate": 1.0,
        }
    else:
        assert saved.state == "review_incomplete"


@pytest.mark.parametrize(
    "corruption",
    [
        "assessment",
        "evidence",
        "review_digest",
        "execution_digest",
        "partial_assessment",
        "missing_digest",
        "missing_budget",
        "configuration",
        "blank_configuration_digest",
        "failed_verdict",
        "rubric",
        "review_schema",
    ],
)
async def test_corrupt_or_incompatible_resume_rejects_before_model_calls(
    question_provider_redis, interrupted_report, corruption
):
    output = interrupted_report
    payload = load_yaml_mapping(output)
    if corruption == "assessment":
        payload["run"]["cases"][0]["assessment"]["answer"] = "Tampered answer"
    elif corruption == "evidence":
        payload["run"]["cases"][0]["input"]["evidence"][0]["source"]["content"] = (
            "Tampered evidence"
        )
    elif corruption == "review_digest":
        payload["review"]["cases"][0]["output_digest"] = "wrong"
    elif corruption == "execution_digest":
        payload["review_executions"][0]["output_digest"] = "wrong"
        payload["review_executions"][0]["verdict"]["output_digest"] = "wrong"
    elif corruption == "partial_assessment":
        payload["run"]["cases"].pop()
    elif corruption == "missing_digest":
        payload["run"]["cases"][0].pop("output_digest")
    elif corruption == "missing_budget":
        payload.pop("budget")
    elif corruption == "configuration":
        payload["review_configuration"]["instructions"] = "Changed instructions"
    elif corruption == "blank_configuration_digest":
        payload["review_configuration"]["content_digest"] = ""
    elif corruption == "failed_verdict":
        payload["review"]["cases"][1]["qualifiers_preserved"] = {
            key: True for key in payload["review"]["cases"][1]["qualifiers_preserved"]
        }
    elif corruption == "rubric":
        payload["review"]["cases"][0]["qualifiers_preserved"] = {}
    else:
        payload["review_configuration"]["schema_version"] = "unsupported"
        payload["review_configuration"].pop("content_digest")
    write_evaluation_yaml(output, payload)
    saved_bytes = output.read_bytes()

    def unexpected(messages, info):
        pytest.fail("Corrupt resume dispatched a model")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(unexpected)),
        pytest.raises(ValueError),
    ):
        await evaluation_cli.resume_extraction(output)

    assert output.read_bytes() == saved_bytes


@pytest.mark.parametrize("failure_stage", ["before_dispatch", "after_result"])
async def test_atomic_replacement_failure_preserves_completed_reviews_and_budget(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    tmp_path,
    monkeypatch,
    failure_stage,
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})
    output = tmp_path / "report.yaml"
    replace = Path.replace
    dispatched = []

    def fail_replace(path, target):
        payload = load_yaml_mapping(path)
        reservations = payload["review_reservations"]
        executions = payload["review_executions"]
        if failure_stage == "before_dispatch":
            fail = (
                reservations
                and reservations[-1]["case_id"] == fixtures.cases[1].case_id
            )
        else:
            fail = len(executions) == 2
        if fail:
            raise OSError("Injected atomic replacement failure")
        return replace(path, target)

    def review_response(messages, info):
        data = input_data(messages)
        dispatched.append(case_id_of(data))
        return model_response(info, supported_finding_review(data))

    with (
        monkeypatch.context() as patch,
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(review_response)),
        pytest.raises(OSError, match="replacement failure"),
    ):
        patch.setattr(Path, "replace", fail_replace)
        await evaluate_extraction(fixtures, configuration, prices, output)

    saved = ExtractionReport.model_validate(load_yaml_mapping(output))
    assert len(saved.run.cases) == len(fixtures.cases)
    assert saved.review.cases[0].finding_and_answer is not None
    assert len(saved.review_executions) == 1
    assert len(saved.review_reservations) == (failure_stage == "after_result")
    assert dispatched == [
        case.case_id
        for case in fixtures.cases[: 2 if failure_stage == "after_result" else 1]
    ]
    assert list(tmp_path.iterdir()) == [output]
    dispatched.clear()

    def unexpected(messages, info):
        pytest.fail("Resume dispatched an assessment")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        recovered = await evaluation_cli.resume_extraction(output)

    assert recovered.state == "complete"
    assert dispatched == [case.case_id for case in fixtures.cases[1:]]
    assert recovered.summary.estimated_cost_usd == (
        None if failure_stage == "after_result" else pytest.approx(0.00008)
    )
    assert recovered.summary.known_cost_subtotal_usd == pytest.approx(0.00008)
    assert recovered.summary.budget_accounted_requests == (
        7 if failure_stage == "after_result" else 4
    )
    assert recovered.summary.budget_accounted_cost_usd == (
        pytest.approx(0.00368)
        if failure_stage == "after_result"
        else pytest.approx(0.00008)
    )
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize("already_complete", [False, True])
def test_resume_command_uses_saved_inputs_and_complete_report_makes_no_requests(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    tmp_path,
    monkeypatch,
    already_complete,
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})
    output = tmp_path / "report.yaml"

    def initial_review(messages, info):
        data = input_data(messages)
        if not already_complete and case_id_of(data) == fixtures.cases[1].case_id:
            raise ModelHTTPError(400, model_name="gpt-6-luna")
        return model_response(info, supported_finding_review(data))

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(initial_review)),
    ):
        original = asyncio.run(
            evaluate_extraction(fixtures, configuration, prices, output)
        )
    saved_bytes = output.read_bytes()
    changed_inputs = tmp_path / "changed.yaml"
    changed_inputs.write_text("invalid: replacement inputs\n", encoding="utf-8")
    monkeypatch.setattr(evaluation_cli, "__file__", str(tmp_path / "missing/run.py"))
    monkeypatch.setitem(
        AGENT_REGISTRY,
        "sec_question",
        AGENT_REGISTRY["sec_question"].model_copy(
            update={"max_tokens": 1, "output_retries": 0}
        ),
    )
    calls = []

    def unexpected_assessment(messages, info):
        pytest.fail("Resume dispatched an assessment")

    def review_response(messages, info):
        if already_complete:
            pytest.fail("Completed resume dispatched a review")
        data = input_data(messages)
        calls.append(case_id_of(data))
        assert info.instructions == original.review_configuration.instructions
        assert info.model_settings["openai_reasoning_effort"] == "low"
        return model_response(info, supported_finding_review(data))

    arguments = [
        "--resume",
        "--output",
        str(output),
        "--fixtures",
        str(changed_inputs),
        "--prices",
        str(changed_inputs),
        "--configuration",
        str(changed_inputs),
        "--max-requests",
        "1000",
        "--max-estimated-cost-usd",
        "1000",
    ]
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected_assessment)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        denied = CliRunner().invoke(evaluation_cli.main, arguments)
        assert denied.exit_code == 2
        assert "--live is required" in denied.output
        assert output.read_bytes() == saved_bytes
        result = CliRunner().invoke(evaluation_cli.main, ["--live", *arguments])

    assert result.exit_code == 0, result.output
    assert "state complete" in result.output
    assert str(output) in result.output
    if already_complete:
        assert calls == []
        assert output.read_bytes() == saved_bytes
    else:
        assert calls == [case.case_id for case in fixtures.cases[1:]]
    recovered = ExtractionReport.model_validate(load_yaml_mapping(output))
    assert recovered.run.model_dump(mode="json") == original.run.model_dump(mode="json")
    assert recovered.budget == original.budget
    assert recovered.review_configuration == original.review_configuration
    assert recovered.review.cases[0].model_dump() == (
        original.review.cases[0].model_dump()
    )
    assert recovered.state == "complete"
    assert recovered.summary.review_complete is True
    if not already_complete:
        assert original.state == "review_incomplete"
        assert recovered.review_executions[1].failure.failure_type == (
            "provider_failure"
        )
        assert recovered.summary.review_failures == 1
        assert recovered.summary.estimated_cost_usd is None
        assert recovered.summary.known_cost_subtotal_usd == pytest.approx(0.00008)


async def test_successful_resume_includes_known_failed_attempt_costs(
    question_provider_redis, evaluation_inputs, assess_references, tmp_path
):
    fixtures, configuration, prices = evaluation_inputs
    # A third case stays unreviewed after the failure, leaving review unfinished.
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:3]})
    output = tmp_path / "report.yaml"

    def malformed(messages, info):
        data = input_data(messages)
        proposal = supported_finding_review(data)
        if case_id_of(data) == fixtures.cases[1].case_id:
            proposal["qualifiers"] = []
        return model_response(info, proposal)

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(malformed)),
    ):
        failed = await evaluate_extraction(fixtures, configuration, prices, output)

    assert failed.summary.review_cost_usd is None  # Review stage unfinished.
    assert failed.summary.known_cost_subtotal_usd == pytest.approx(0.00012)

    def complete(messages, info):
        return model_response(info, supported_finding_review(input_data(messages)))

    def unexpected(messages, info):
        pytest.fail("Resume dispatched an assessment")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(complete)),
    ):
        recovered = await evaluation_cli.resume_extraction(output)

    assert recovered.state == "complete"
    assert recovered.summary.review_complete is True
    assert recovered.summary.review_failures == 1
    assert recovered.summary.review_cost_usd == pytest.approx(0.0001)
    assert recovered.summary.estimated_cost_usd == pytest.approx(0.00016)
    assert recovered.summary.budget_accounted_cost_usd == pytest.approx(0.00016)
    assert recovered.summary.retries.model_dump() == {
        "requests": 8,
        "provider": 0,
        "output_validation": 1,
    }


def input_data(messages):
    prompt = next(
        part.content
        for message in messages
        for part in message.parts
        if isinstance(part, UserPromptPart)
    )
    return json.loads(prompt.split("\n", 1)[1])


def model_response(info, payload, *, known_usage=True):
    return ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, payload)],
        usage=RequestUsage(input_tokens=100, output_tokens=20)
        if known_usage
        else RequestUsage(details={"reasoning_tokens": 0}),
        model_name="gpt-6-luna",
    )


def case_id_of(packet):
    """Identify the reviewed case; v2 review packets omit case IDs."""
    return next(
        case.case_id
        for case in load_reviewed_fixtures(FIXTURE_PATH).cases
        if case.question == packet["question"]
    )


def v1_claim_verdict(measurement):
    """Judge every finding as the retired v1 claim grader saved it."""
    assessment = measurement.assessment
    statements = [finding.statement for finding in assessment.findings] or (
        [assessment.answer] if assessment.answer else []
    )
    return CaseReview(
        case_id=measurement.case.case_id,
        output_digest=measurement.output_digest,
        claims=tuple(
            ClaimReview(statement=item, supported=True, reason="Disclosed.")
            for item in statements
        ),
        qualifiers_preserved={
            key: True for key in measurement.case.required_qualifiers
        },
        gaps_identified={key: True for key in measurement.case.material_gaps},
        notes="Saved v1 claim review.",
    )


def as_saved_v1_report(report, *, finish=False):
    """Rewrite review verdicts as a report the retired v1 grader saved.

    With finish, failed reviews also receive verdicts, completing the report.
    """
    measurements = {item.case.case_id: item for item in report.run.cases}
    executions = tuple(
        execution.model_copy(
            update={
                "verdict": v1_claim_verdict(measurements[execution.case_id]),
                "failure": None,
            }
        )
        if execution.verdict is not None or finish
        else execution
        for execution in report.review_executions
    )
    return update_review_progress(
        report.model_copy(
            update={
                "review_configuration": saved_v1_reviewer(report.run.configuration),
                "review_executions": executions,
            }
        )
    )


@pytest.fixture(scope="module")
def evaluation_inputs():
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    # Cost/recovery assertions use a fixed test policy, independent of runtime tuning.
    snapshot = candidate_configuration().model_dump(exclude={"content_digest"})
    snapshot["execution_limits"].update(
        max_requests=3,
        max_input_tokens=24_000,
        max_output_tokens=6_000,
        provider_retries=1,
        output_retries=1,
    )
    configuration = AssessmentConfiguration.model_validate(snapshot)
    prices = TokenPrices(
        model="gpt-6-luna",
        input_per_million=0.1,
        output_per_million=0.5,
        source="test",
        checked_on="2026-10-04",
    )
    return fixtures, configuration, prices


@pytest.fixture(scope="module")
def assess_references(evaluation_inputs):
    fixtures, _, _ = evaluation_inputs
    references = {
        case.case_id: reference_span_proposal(case) for case in fixtures.cases
    }

    def respond(messages, info):
        data = input_data(messages)
        assert (
            not {
                "expected_status",
                "required_qualifiers",
                "material_gaps",
                "review_notes",
                "reference_proposal",
            }
            & data.keys()
        )
        question_id = data["question_input"]["question"]["question_id"]
        return model_response(info, references[question_id].model_dump(mode="json"))

    return respond


async def test_reviewer_failure_preserves_measurements_and_cannot_pass(
    question_provider_redis, evaluation_inputs, assess_references, tmp_path
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})
    output = tmp_path / "report.yaml"
    seen = []

    def review_response(messages, info):
        data = input_data(messages)
        seen.append(case_id_of(data))
        if case_id_of(data) == fixtures.cases[0].case_id:
            raise ModelHTTPError(400, model_name="gpt-6-luna")
        return model_response(info, supported_finding_review(data))

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        await evaluate_extraction(fixtures, configuration, prices, output)

    report = ExtractionReport.model_validate(load_yaml_mapping(output))
    assert report.state == "review_incomplete"
    assert len(report.run.cases) == len(fixtures.cases)
    assert all(item.assessment for item in report.run.cases)
    assert seen == [fixtures.cases[0].case_id]
    assert report.review_executions[0].failure.failure_type == "provider_failure"
    assert report.review.cases[0].claims == ()
    assert not any(report.review.cases[0].qualifiers_preserved.values())
    assert report.summary.execution_failures == 0
    assert report.summary.review_failures == 1
    assert report.summary.review_complete is False
    assert report.summary.eligible_for_initial_route is False
    assert report.summary.review_cost_usd is None
    assert report.summary.known_cost_subtotal_usd == pytest.approx(0.00004)


@pytest.mark.parametrize("review_fails", [False, True])
async def test_review_provider_cleanup_failure_fails_review_only_without_primary_error(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    monkeypatch,
    caplog,
    review_fails,
):
    from app.services.research_jobs.question_assessment import agent as agent_module

    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
    ):
        measured = await measure_extraction(
            fixtures, configuration, prices, mode="live"
        )
    close_calls = 0

    async def failing_close():
        nonlocal close_calls
        close_calls += 1
        raise RuntimeError("close failed")

    real_question_model = agent_module.question_model

    def model_with_failing_close(model_configuration):
        model = real_question_model(model_configuration)
        monkeypatch.setattr(model.provider.client, "close", failing_close)
        return model

    monkeypatch.setattr(agent_module, "question_model", model_with_failing_close)

    def review_response(messages, info):
        if review_fails:
            raise ModelHTTPError(400, model_name="gpt-6-luna")
        return model_response(info, supported_finding_review(input_data(messages)))

    with (
        models.override_allow_model_requests(False),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        execution = await run_review_agent(
            measured.cases[0], review_configuration(configuration)
        )

    assert close_calls == 1
    assert execution.verdict is None
    assert execution.failure.failure_type == "provider_failure"
    if review_fails:
        assert execution.failure.error_type == "ModelHTTPError"
        assert (
            "Review provider cleanup failed while handling ModelHTTPError: RuntimeError"
            in caplog.text
        )
    else:
        assert execution.failure.error_type == "RuntimeError"
        assert "Review provider cleanup failed" not in caplog.text


@pytest.mark.parametrize(
    # Duplicate and renamed keys take the same key-set branch as a missing key.
    "malformation",
    ["missing", "non_boolean", "missing_finding"],
)
async def test_invalid_review_rubric_exhausts_bounded_correction_without_passing(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    tmp_path,
    malformation,
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    requests = 0

    def review_response(messages, info):
        nonlocal requests
        requests += 1
        proposal = supported_finding_review(input_data(messages))
        if malformation == "missing":
            proposal["qualifiers"] = []
        elif malformation == "non_boolean":
            proposal["qualifiers"][0]["satisfied"] = "true"
        else:
            proposal["findings"] = []
        return model_response(info, proposal)

    output = tmp_path / "report.yaml"
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        await evaluate_extraction(fixtures, configuration, prices, output)

    report = ExtractionReport.model_validate(load_yaml_mapping(output))
    execution = report.review_executions[0]
    assert requests == 2
    assert execution.output_retry_count == 1
    assert execution.failure.failure_type == "malformed_output"
    assert len(execution.attempts) == 2
    assert execution.model_messages
    assert report.summary.eligible_for_initial_route is False
    assert report.summary.review_cost_usd == pytest.approx(0.00004)
    assert report.summary.estimated_cost_usd == pytest.approx(0.00006)


@pytest.mark.parametrize("ceiling", ["requests", "cost"])
async def test_combined_limits_reject_before_either_agent_runs(
    evaluation_inputs, tmp_path, ceiling
):
    fixtures, configuration, prices = evaluation_inputs
    # Three nonempty assessments: 9 requests and $0.0162 maximum.
    # Four reviews: 12 requests and $0.0144 maximum. Combined: 21 and $0.0306.
    limits = (
        {"max_requests": 20}
        if ceiling == "requests"
        else {"max_estimated_cost_usd": 0.03}
    )

    def unexpected(messages, info):
        pytest.fail("Combined preflight rejection dispatched an agent")

    output = tmp_path / "report.yaml"
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected)),
        finding_review_agent.override(model=FunctionModel(unexpected)),
        pytest.raises(ValueError, match="ceiling"),
    ):
        await evaluate_extraction(fixtures, configuration, prices, output, **limits)

    assert not output.exists()


@pytest.mark.parametrize("judgment", ["unsupported", "qualifier", "gap"])
async def test_semantic_errors_change_quality_independently_of_exact_citations(
    question_provider_redis, evaluation_inputs, tmp_path, judgment
):
    fixtures, configuration, prices = evaluation_inputs
    case = fixtures.cases[2]
    fixtures = fixtures.model_copy(update={"cases": (case,)})
    proposal = reference_span_proposal(case).model_dump(mode="json")
    proposal["answer"] = "Operating margin increased by 5 percentage points."
    proposal["findings"][0]["statement"] = (
        "Operating margin increased by 5 percentage points."
    )

    def assess_response(messages, info):
        return model_response(info, proposal)

    def review_response(messages, info):
        data = input_data(messages)
        assert data["assessment"]["answer"] == proposal["answer"]
        review = supported_finding_review(data)
        if judgment == "unsupported":
            review["findings"][0]["support"] = "contradicted"
        elif judgment == "qualifier":
            review["qualifiers"][0]["satisfied"] = False
        else:
            review["gaps"][0]["satisfied"] = False
        return model_response(info, review)

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_response)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        report = await evaluate_extraction(
            fixtures, configuration, prices, tmp_path / "report.yaml"
        )

    summary = report.summary
    assert summary.review_complete is True
    assert summary.finding_and_answer_review.supported_findings == (
        0 if judgment == "unsupported" else 1
    )
    assert summary.qualifier_preservation.rate == (0 if judgment == "qualifier" else 1)
    assert summary.missed_material_gaps.missed == (1 if judgment == "gap" else 0)
    assert summary.citation_validity.accepted_exact_passages == len(
        proposal["passages"][0]["span_ids"]
    )
    assert summary.citation_validity.invalid_published_passages == 0
    assert summary.status_errors == 0
    assert summary.eligible_for_initial_route is False


@pytest.mark.parametrize("unknown_stage", [None, "assessment", "review"])
async def test_complete_review_requires_known_stage_costs_and_model_identity_for_route_eligibility(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    tmp_path,
    unknown_stage,
):
    fixtures, configuration, prices = evaluation_inputs
    # Eligibility needs a material-gap judgment; two reviews also retain the
    # mixed known/missing model identities checked for the baseline case.
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})

    def assess_response(messages, info):
        response = assess_references(messages, info)
        if unknown_stage == "assessment":
            response.usage = RequestUsage(details={"reasoning_tokens": 0})
        return response

    def review_response(messages, info):
        return model_response(
            info,
            supported_finding_review(input_data(messages)),
            known_usage=unknown_stage != "review",
        )

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_response)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        report = await evaluate_extraction(
            fixtures,
            configuration,
            prices,
            tmp_path / "report.yaml",
            max_estimated_cost_usd=0.0306,
        )

    # Eligibility scores the claim verdicts of saved v1 reports.
    saved = as_saved_v1_report(report)
    executions = saved.review_executions
    summary = summarize_extraction(
        saved.run, saved.review, review_executions=executions
    )
    assert summary.review_complete is True
    assert summary.eligible_for_initial_route is (unknown_stage is None)
    assert summary.assessment_cost_usd == (
        None if unknown_stage == "assessment" else pytest.approx(0.00004)
    )
    assert summary.review_cost_usd == (
        None if unknown_stage == "review" else pytest.approx(0.00004)
    )
    assert summary.estimated_cost_usd == (
        None if unknown_stage in {"assessment", "review"} else pytest.approx(0.00008)
    )
    if unknown_stage is None:
        # Eligibility requires each review's execution record.
        assert (
            summarize_extraction(saved.run, saved.review).eligible_for_initial_route
            is False
        )
        # A review without its reported model identity also blocks eligibility.
        unidentified = (
            executions[0].model_copy(update={"reported_models": ()}),
            *executions[1:],
        )
        assert (
            summarize_extraction(
                saved.run, saved.review, review_executions=unidentified
            ).eligible_for_initial_route
            is False
        )


async def test_failed_assessment_skips_review_and_records_false_rubric(
    question_provider_redis, evaluation_inputs, assess_references, tmp_path
):
    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(
        update={"cases": (fixtures.cases[0], fixtures.cases[3])}
    )
    seen = []

    def assess_response(messages, info):
        if (
            input_data(messages)["question_input"]["question"]["question_id"]
            == fixtures.cases[0].case_id
        ):
            raise ModelHTTPError(400, model_name="gpt-6-luna")
        return assess_references(messages, info)

    def review_response(messages, info):
        data = input_data(messages)
        seen.append(case_id_of(data))
        return model_response(info, supported_finding_review(data))

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_response)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        report = await evaluate_extraction(
            fixtures, configuration, prices, tmp_path / "report.yaml"
        )

    assert fixtures.cases[0].case_id not in seen
    assert (
        fixtures.cases[1].case_id in seen
    )  # Model-free empty evidence still gets review.
    assert report.run.cases[0].failure.failure_type == "provider_failure"
    assert report.review.cases[0].claims == ()
    assert all(
        value is False for value in report.review.cases[0].qualifiers_preserved.values()
    )
    assert report.summary.execution_failures == 1
    assert report.summary.review_failures == 0
    assert report.summary.review_complete is True
    assert report.summary.eligible_for_initial_route is False


async def test_review_provider_and_validation_retries_share_attempt_limit_and_costs(
    question_provider_redis, evaluation_inputs, assess_references, tmp_path
):
    fixtures, configuration, prices = evaluation_inputs
    # The shortest cited case leaves room for two reviews within the token budget.
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[1],)})
    requests = 0

    def review_response(messages, info):
        nonlocal requests
        requests += 1
        if requests == 1:
            raise ModelHTTPError(503, model_name="gpt-6-luna")
        proposal = supported_finding_review(input_data(messages))
        if requests == 2:
            proposal["qualifiers"] = []
        return model_response(info, proposal)

    output = tmp_path / "report.yaml"
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        await evaluate_extraction(fixtures, configuration, prices, output)

    report = ExtractionReport.model_validate(load_yaml_mapping(output))
    execution = report.review_executions[0]
    assert [attempt.outcome for attempt in execution.attempts] == [
        "provider_error",
        "response",
        "response",
    ]
    assert execution.provider_retry_count == 1
    assert execution.output_retry_count == 1
    assert execution.model_usage["requests"] == 3
    assert report.summary.review_complete is True
    assert report.summary.estimated_cost_usd is None
    assert report.summary.review_known_cost_subtotal_usd == pytest.approx(0.00004)
    assert report.summary.known_cost_subtotal_usd == pytest.approx(0.00006)
    assert report.summary.retries.model_dump() == {
        "provider": 1,
        "output_validation": 1,
        "requests": 4,
    }
    assert report.summary.eligible_for_initial_route is False

    # Some saved providers can report usage even for an unsuccessful attempt.
    known_attempt = execution.attempts[0].model_copy(
        update={"usage": {"input_tokens": 40, "output_tokens": 10}}
    )
    known_execution = execution.model_copy(
        update={"attempts": (known_attempt, *execution.attempts[1:])}
    )
    summary = summarize_extraction(
        report.run, report.review, review_executions=(known_execution,)
    )
    assert summary.review_cost_usd == pytest.approx(0.000049)
    assert summary.estimated_cost_usd == pytest.approx(0.000069)


@pytest.mark.parametrize(
    "limit, value, expected_failure, dispatched",
    [
        ("max_input_bytes", 1, "input_rejected", 0),
        ("max_input_tokens", 1, "input_rejected", 0),
        ("max_output_bytes", 1, "malformed_output", 2),
        ("max_output_tokens", 1, "budget_exhausted", 1),
        ("max_requests", 1, "budget_exhausted", 1),
        ("timeout_seconds", 0.05, "timeout", 1),
    ],
)
async def test_review_invocation_enforces_its_own_execution_limits(
    question_provider_redis,
    evaluation_inputs,
    assess_references,
    limit,
    value,
    expected_failure,
    dispatched,
    phase_timeout,
    observe_task,
    task_result,
):
    from app.services.research_jobs.question_assessment import agent as agent_module

    fixtures, configuration, prices = evaluation_inputs
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(assess_references)),
    ):
        measured = await measure_extraction(
            fixtures, configuration, prices, mode="live"
        )
    review_snapshot = review_configuration(configuration).model_dump(
        exclude={"content_digest"}
    )
    review_snapshot["execution_limits"][limit] = value
    reviewer = ModelConfiguration.model_validate(review_snapshot)
    requests = 0
    entered_provider = asyncio.Event()

    async def review_response(messages, info):
        nonlocal requests
        requests += 1
        assert info.function_tools == []
        assert info.model_settings["extra_headers"]["x-litellm-num-retries"] == "0"
        assert (
            info.model_settings["max_tokens"]
            <= reviewer.execution_limits.max_output_tokens
        )
        if limit == "max_requests":
            raise ModelHTTPError(503, model_name="gpt-6-luna")
        if limit == "timeout_seconds":
            entered_provider.set()
            await asyncio.Event().wait()
        return model_response(info, supported_finding_review(input_data(messages)))

    with (
        models.override_allow_model_requests(False),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        if limit == "timeout_seconds":
            timeout_scope = phase_timeout(agent_module, seconds=value)
            async with observe_task(
                run_review_agent(measured.cases[0], reviewer)
            ) as task:
                await asyncio.wait_for(entered_provider.wait(), 10)
                timeout_scope.reschedule(asyncio.get_running_loop().time())
                execution = await task_result(task)
        else:
            execution = await run_review_agent(measured.cases[0], reviewer)

    assert requests == dispatched
    assert len(execution.attempts) == dispatched
    assert execution.verdict is None
    assert execution.failure.failure_type == expected_failure
