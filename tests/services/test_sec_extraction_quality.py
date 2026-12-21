"""Extraction evaluation at the approved assessment and report seams."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import yaml
from click.testing import CliRunner
from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.usage import RequestUsage
from sec_extraction_test_fixtures import (
    evaluation_plan,
    isolated_question_provider,
    prepared_inputs_file,
    reference_span_proposal,
    saved_v1_reviewer,
    supported_finding_review,
    word_span_inputs,
)

from app.agents.settings import AGENT_REGISTRY, AgentThinkingLevel
from evaluation.sec_extraction import run as cli
from evaluation.sec_extraction.configuration import (
    AssessmentEvaluationEnvelope,
    candidate_configuration as evaluation_configuration,
    review_configuration,
)
from evaluation.sec_extraction.measure import measure_extraction
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import (
    ExtractionReport,
    ExtractionReview,
    ExtractionRun,
)
from evaluation.sec_extraction.summary import summarize_extraction
from evaluation.sec_extraction.checkpoint_contract import (
    AssessmentEvaluationCheckpointError,
    InvocationBudget,
    OfflineRunCheckpoint,
)
from evaluation.sec_extraction.review_contract import finding_review_agent
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from evaluation.common.output import (
    write_evaluation_yaml,
)
from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchRequestReservation,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
    prepare_span_input,
)
from app.services.documents.sec_edgar.chunk_citation_spans import (
    VERSION as STRUCTURAL_VERSION,
    ChunkCitationSpans,
)
from app.config.strict_yaml_loader import load_yaml_mapping


FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures/sec_extraction/fixtures.yaml"
)
PACKAGED_FIXTURES = Path(cli.__file__).parent / "benchmarks/fixtures.yaml"


@pytest.fixture(scope="module")
def frozen_envelope():
    assessment = evaluation_configuration()
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    return AssessmentEvaluationEnvelope(
        envelope_id="small-baseline-check",
        version="v1",
        benchmark_id=fixtures.fixture_id,
        benchmark_digest=fixtures.digest,
        case_ids=("supported",),
        assessment=assessment,
        reviewer=review_configuration(assessment),
        max_cases=1,
        max_requests=6,
        max_estimated_cost_usd=0.1,
    )


def test_command_help_lists_live_opt_in_and_experiment_options():
    result = CliRunner().invoke(cli.main, ["--help"])

    assert result.exit_code == 0
    for option in (
        "--live",
        "--fixtures",
        "--prices",
        "--configuration",
        "--output",
        "--max-cases",
        "--max-requests",
        "--max-estimated-cost-usd",
    ):
        assert option in result.output


def test_versioned_envelope_selects_frozen_cases_and_review_policy_without_calls(
    tmp_path, frozen_envelope
):
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:1]})
    envelope_path = tmp_path / "assessment-envelope.yaml"
    write_evaluation_yaml(
        envelope_path,
        frozen_envelope.model_dump(mode="json"),
    )

    result = CliRunner().invoke(
        cli.main,
        [
            "--validate-only",
            "--configuration",
            str(envelope_path),
            "--fixtures",
            str(FIXTURE_PATH),
            "--prepared-inputs",
            prepared_inputs_file(tmp_path, fixtures),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Validated 1 cases" in result.output


async def test_python_evaluation_rejects_ceilings_different_from_frozen_envelope(
    frozen_envelope, tmp_path
):
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    prices = TokenPrices.model_validate(
        load_yaml_mapping(Path(cli.__file__).parent / "benchmarks/prices.yaml")
    )

    with pytest.raises(ValueError, match="ceilings differ"):
        await cli.evaluate_extraction(
            evaluation_plan(
                fixtures,
                frozen_envelope.assessment,
                prices,
                max_cases=1,
                max_requests=7,
                max_estimated_cost_usd=0.1,
                envelope=frozen_envelope,
            ),
            tmp_path / "report.yaml",
        )

    assert not (tmp_path / "report.yaml").exists()


async def test_live_evaluation_requires_checkpoint_before_model_call(tmp_path):
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    prices = TokenPrices.model_validate(
        load_yaml_mapping(Path(cli.__file__).parent / "benchmarks/prices.yaml")
    )
    dispatched = 0

    def unexpected_request(messages, info):
        nonlocal dispatched
        dispatched += 1
        pytest.fail("Missing durable checkpoint must stop provider dispatch")

    with (
        models.override_allow_model_requests(True),
        question_agent.override(model=FunctionModel(unexpected_request)),
        pytest.raises(ValueError, match="requires a durable checkpoint"),
    ):
        await cli.evaluate_extraction(
            evaluation_plan(
                fixtures,
                evaluation_configuration(),
                prices,
                max_cases=1,
                prepared_inputs=word_span_inputs(fixtures),
            ),
            tmp_path / "report.yaml",
        )

    assert dispatched == 0


def test_unsupported_reviewer_version_fails_envelope_preflight(frozen_envelope):
    snapshot = frozen_envelope.model_dump(exclude={"content_digest"})
    snapshot["reviewer"]["validator_version"] = "unknown-review/v1"
    snapshot["reviewer"].pop("content_digest")

    with pytest.raises(ValueError, match="unsupported contract versions"):
        AssessmentEvaluationEnvelope.model_validate(snapshot)


def test_v1_grader_envelope_stays_readable_but_a_new_run_with_it_is_refused(
    tmp_path, frozen_envelope
):
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:1]})
    snapshot = frozen_envelope.model_dump(mode="json", exclude={"content_digest"})
    snapshot["reviewer"] = saved_v1_reviewer(frozen_envelope.assessment).model_dump(
        mode="json"
    )
    envelope_path = tmp_path / "assessment-envelope.yaml"
    write_evaluation_yaml(
        envelope_path,
        AssessmentEvaluationEnvelope.model_validate(snapshot).model_dump(mode="json"),
    )

    result = CliRunner().invoke(
        cli.main,
        [
            "--validate-only",
            "--configuration",
            str(envelope_path),
            "--fixtures",
            str(FIXTURE_PATH),
            "--prepared-inputs",
            prepared_inputs_file(tmp_path, fixtures),
        ],
    )

    assert result.exit_code == 2
    assert "The v1 grader is retired" in result.output


def test_unsupported_reviewer_model_option_fails_before_assessment_dispatch(
    frozen_envelope,
):
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    snapshot = frozen_envelope.model_dump(exclude={"content_digest"})
    snapshot["reviewer"].pop("content_digest")
    snapshot["reviewer"]["model_settings"] = {"openai_truncation": "auto"}
    envelope = AssessmentEvaluationEnvelope.model_validate(snapshot)
    prices = TokenPrices.model_validate(
        load_yaml_mapping(Path(cli.__file__).parent / "benchmarks/prices.yaml")
    )

    with pytest.raises(ValueError, match="cannot be silently truncated"):
        evaluation_plan(
            fixtures,
            envelope.assessment,
            prices,
            envelope=envelope,
            prepared_inputs=word_span_inputs(fixtures),
        )


async def test_full_input_preflight_rejects_late_oversize_case_before_first_call():
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    oversized = fixtures.cases[1].model_copy(update={"evidence": ("X" * 200_000,)})
    selected = fixtures.model_copy(update={"cases": (fixtures.cases[0], oversized)})
    configuration = evaluation_configuration()
    snapshot = configuration.model_dump(exclude={"content_digest"})
    snapshot["execution_limits"]["max_input_bytes"] = 50_000
    pinned = AssessmentConfiguration.model_validate(snapshot)
    prices = TokenPrices.model_validate(
        load_yaml_mapping(Path(cli.__file__).parent / "benchmarks/prices.yaml")
    )
    requests = 0

    def unexpected_request(messages, info):
        nonlocal requests
        requests += 1
        pytest.fail("No case may dispatch before the full input preflight")

    with (
        question_agent.override(model=FunctionModel(unexpected_request)),
        pytest.raises(ValueError, match="pinned input byte limit"),
    ):
        await measure_extraction(
            evaluation_plan(
                selected,
                pinned,
                prices,
                max_cases=2,
                prepared_inputs=word_span_inputs(selected),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )

    assert requests == 0


def test_span_preflight_requires_verified_prepared_html_span_manifest():
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    fixtures = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    prices = TokenPrices(
        input_per_million=0.25,
        output_per_million=2,
        source="test",
        checked_on="2026-10-03",
        model="gpt-6-luna",
    )

    with pytest.raises(ValueError, match="verified prepared HTML span manifest"):
        evaluation_plan(fixtures, initial_configuration(), prices, max_cases=1)


async def test_span_dispatch_uses_manifest_frozen_before_run_checkpoint(
    tmp_path, monkeypatch
):
    import app.services.research_jobs.question_assessment.agent as agent_module

    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    case = fixtures.cases[0]
    fixtures = fixtures.model_copy(update={"cases": (case,)})
    question_input = case.question_input()
    prepared = prepare_span_input(
        question_input,
        {
            item.evidence_ref: ChunkCitationSpans(
                version=STRUCTURAL_VERSION,
                document_sha256=item.source.document_sha256,
                chunk_sha256=item.source.chunk_content_sha256,
                section_path=item.source.section_path,
                spans=(),
            )
            for item in question_input.evidence
        },
    )
    caller_inputs = {case.case_id: prepared}
    dispatched = 0

    class StopAfterMeasurement(Exception):
        pass

    class FakeBudget(InvocationBudget):
        async def reserve_request(self, *, input_tokens, output_tokens):
            return QuestionBatchRequestReservation(uuid4(), output_tokens)

        async def reconcile_request(
            self, reservation_id, *, input_tokens, output_tokens
        ):
            return None

        async def observe(self, attempts):
            return None

    class StopAfterMeasurementRun(OfflineRunCheckpoint):
        def budget_for(self, case_id, phase):
            return FakeBudget()

        async def save_case(self, measurement):
            raise StopAfterMeasurement(str(measurement.failure))

    class MutatingCheckpoint:
        async def create_run(self, *args, prepared_inputs, **kwargs):
            assert prepared_inputs[case.case_id] == prepared
            caller_inputs[case.case_id] = PreparedCitationInput(
                "changed after checkpoint", "0" * 64, "0" * 64, prepared.manifest
            )
            return uuid4()

        def bind(self, run_id):
            return StopAfterMeasurementRun()

    def respond(messages, info):
        nonlocal dispatched
        dispatched += 1
        raise ModelHTTPError(400, model_name="gpt-6-luna")

    monkeypatch.setattr(
        agent_module, "question_model", lambda _: FunctionModel(respond)
    )

    with (
        isolated_question_provider(),
        models.override_allow_model_requests(False),
        pytest.raises(StopAfterMeasurement) as stopped,
    ):
        await cli.evaluate_extraction(
            evaluation_plan(
                fixtures,
                initial_configuration(),
                TokenPrices(
                    input_per_million=0.25,
                    output_per_million=2,
                    source="test",
                    checked_on="2026-10-03",
                    model="gpt-6-luna",
                ),
                max_cases=1,
                prepared_inputs=caller_inputs,
            ),
            tmp_path / "report.yaml",
            checkpoint=MutatingCheckpoint(),
        )

    assert dispatched == 1, str(stopped.value)


@pytest.fixture
def experiment_inputs():
    """Supply explicit model and price settings distinct from packaged defaults."""
    configuration = AssessmentConfiguration.model_validate(
        {
            **evaluation_configuration().model_dump(exclude={"content_digest"}),
            "prompt": "Assess this experimental evidence input.",
        }
    )
    prices = TokenPrices.model_validate(
        load_yaml_mapping(Path(cli.__file__).parent / "benchmarks/prices.yaml")
    ).model_copy(update={"input_per_million": 0.2})
    return configuration, prices


@pytest.mark.parametrize("explicit", [False, True], ids=["defaults", "explicit"])
def test_live_command_dispatches_selected_inputs(
    monkeypatch, tmp_path, experiment_inputs, explicit
):
    """Exercise CLI input resolution up to run planning and live dispatch."""
    package = Path(cli.__file__).parent
    output = package / "results/evaluation.yaml"
    fixture_path = package / "benchmarks/fixtures.yaml"
    configuration = evaluation_configuration()
    prices = TokenPrices.model_validate(
        load_yaml_mapping(package / "benchmarks/prices.yaml")
    )
    arguments = ["--live"]
    if explicit:
        configuration, prices = experiment_inputs
        configuration_path = tmp_path / "configuration.yaml"
        prices_path = tmp_path / "prices.yaml"
        write_evaluation_yaml(configuration_path, configuration.model_dump(mode="json"))
        write_evaluation_yaml(prices_path, prices.model_dump(mode="json"))
        fixture_path = FIXTURE_PATH
        output = tmp_path / "report.yaml"
        arguments += [
            "--configuration",
            str(configuration_path),
            "--fixtures",
            str(fixture_path),
            "--prices",
            str(prices_path),
            "--output",
            str(output),
        ]

    planned = object()
    plan = Mock(return_value=planned)
    stop = RuntimeError("Stop at evaluation dispatch")
    evaluate = AsyncMock(side_effect=stop)
    monkeypatch.setattr(cli, "plan_evaluation", plan)
    monkeypatch.setattr(cli, "evaluate_extraction", evaluate)
    result = CliRunner().invoke(cli.main, arguments)

    assert result.exception is stop, result.output
    plan.assert_called_once()
    assert evaluate.await_args.args == (planned, output)
    fixtures = load_reviewed_fixtures(fixture_path)
    assert len(fixtures.cases) == (4 if explicit else 9)
    assert prices.input_per_million == (0.2 if explicit else 0.1)
    (request,) = plan.call_args.args
    assert (request.fixtures, request.assessment, request.prices) == (
        fixtures,
        configuration,
        prices,
    )
    assert request.envelope is None


def test_live_command_persists_review_with_pinned_experiment(
    question_provider_redis, monkeypatch, tmp_path, experiment_inputs
):
    """Run assessment, automated review and report publication through the CLI."""
    monkeypatch.setattr(cli, "AssessmentEvaluationCheckpoint", lambda sessions: None)
    monkeypatch.chdir(tmp_path)
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    expected_configuration, expected_prices = experiment_inputs
    envelope = AssessmentEvaluationEnvelope(
        envelope_id="reviewed-extraction",
        version="v1",
        benchmark_id=fixtures.fixture_id,
        benchmark_digest=fixtures.digest,
        case_ids=tuple(case.case_id for case in fixtures.cases),
        assessment=expected_configuration,
        reviewer=review_configuration(expected_configuration),
        max_cases=4,
        max_requests=24,
        max_estimated_cost_usd=0.5,
    )
    configuration_path = tmp_path / "configuration.yaml"
    prices_path = tmp_path / "prices.yaml"
    output = Path("experiment/report.yaml")
    write_evaluation_yaml(configuration_path, envelope.model_dump(mode="json"))
    write_evaluation_yaml(prices_path, expected_prices.model_dump(mode="json"))
    arguments = [
        "--live",
        "--fixtures",
        str(FIXTURE_PATH),
        "--configuration",
        str(configuration_path),
        "--prices",
        str(prices_path),
        "--output",
        str(output),
        "--prepared-inputs",
        prepared_inputs_file(tmp_path, fixtures),
    ]
    reference = {case.case_id: reference_span_proposal(case) for case in fixtures.cases}

    def respond(messages, info):
        payload = next(
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        data = json.loads(payload.split("\n", 1)[1])
        question = data["question_input"]["question"]["question_id"]
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference[question].model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    saved_run = None

    def review_response(messages, info):
        nonlocal saved_run
        if saved_run is None:
            # The assessment stage is immutable during review. Read its checkpoint
            # once; final report validation still checks every saved review.
            saved = ExtractionReport.model_validate(load_yaml_mapping(output))
            saved_run = saved.run
            assert len(saved_run.cases) == len(fixtures.cases)
        payload = next(
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        data = json.loads(payload.split("\n", 1)[1])
        measured = next(
            item for item in saved_run.cases if item.case.question == data["question"]
        )
        assert data["assessment"]["answer"] == measured.assessment.answer
        assert data["excerpts"] == {
            str(passage.passage_id): passage.exact_excerpt
            for passage in measured.assessment.passages
        }
        assert info.function_tools == []
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, supported_finding_review(data))
            ],
            usage=RequestUsage(input_tokens=200, output_tokens=30),
            model_name="gpt-6-luna",
        )

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
        finding_review_agent.override(model=FunctionModel(review_response)),
    ):
        result = CliRunner().invoke(cli.main, arguments)

    assert result.exit_code == 0, result.output
    report = load_yaml_mapping(output)
    recovered = ExtractionReport.model_validate(report)
    assert recovered.envelope == envelope
    assert recovered.state == "complete"
    assert len(recovered.review.cases) == len(fixtures.cases)
    assert len(recovered.review_executions) == len(fixtures.cases)
    assert recovered.summary.review_complete is True
    assert recovered.summary.review_failures == 0
    assert recovered.review_configuration.model_alias == "gpt-6-luna"
    assert recovered.summary.review_cost_usd == pytest.approx(
        len(fixtures.cases)
        * (200 * expected_prices.input_per_million + 30 * 0.5)
        / 1_000_000
    )
    measured = ExtractionRun.model_validate(report["run"])
    assert len(measured.cases) == len(fixtures.cases)
    assert measured.configuration == expected_configuration
    assert measured.configuration.model_alias == "gpt-6-luna"
    assert measured.configuration.resolved_model_identity == "gpt-6-luna"
    assert measured.configuration.provider_route == "litellm/openai"
    assert measured.configuration.model_settings == {
        "openai_reasoning_effort": "low",
        "openai_send_reasoning_ids": False,
        "openai_service_tier": "default",
    }
    assert measured.configuration.has_bounded_execution_limits
    assert (
        measured.configuration.content_digest != initial_configuration().content_digest
    )
    assert measured.prices == expected_prices
    assert measured.prices.model == "gpt-6-luna"
    assert measured.prices.input_per_million == 0.2
    assert measured.prices.output_per_million == 0.5
    assert measured.prices.source == (
        "https://developers.openai.com/api/docs/models/gpt-6-luna"
    )
    assert measured.prices.checked_on == "2026-11-16"
    assert measured.fixture_review_identity == fixtures.review_identity
    assert all(item.failure is None for item in measured.cases)
    assert any(
        item.audit is None and not item.input.evidence for item in measured.cases
    )
    assert list(output.parent.iterdir()) == [output]
    message = result.output
    assert f"{len(fixtures.cases)} cases" in message
    assert "complete" in message
    assert str(output) in message


@pytest.mark.parametrize(
    "arguments, error",
    [
        ([], "--live"),
        (["--live", "--max-cases", "1"], "Fixture count"),
        (["--live", "--max-requests", "1"], "request ceiling"),
        (["--live", "--max-estimated-cost-usd", "0"], "cost ceiling"),
        (["--live", "--fixtures", "invalid.yaml"], "expected the node content"),
    ],
)
def test_command_rejects_before_provider_calls(monkeypatch, tmp_path, arguments, error):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "invalid.yaml").write_text("cases: [", encoding="utf-8")
    output = tmp_path / "evaluation.yaml"

    def unexpected_request(messages, info):
        pytest.fail("Rejected command dispatched a model request")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected_request)),
    ):
        result = CliRunner().invoke(
            cli.main,
            [
                *arguments,
                "--output",
                str(output),
                "--prepared-inputs",
                str(
                    prepared_inputs_file(
                        tmp_path, load_reviewed_fixtures(PACKAGED_FIXTURES)
                    )
                ),
            ],
        )

    assert result.exit_code == 2
    assert error in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    "override", ["configuration", "prices", "missing_model", "resolved_model"]
)
def test_command_rejects_unmatched_prices_before_dispatch(
    question_provider_redis, tmp_path, override
):
    configuration = evaluation_configuration()
    prices = load_yaml_mapping(Path(cli.__file__).parent / "benchmarks/prices.yaml")
    prices["model"] = "gpt-6-luna"
    if override == "configuration":
        configuration = AssessmentConfiguration.model_validate(
            {
                **configuration.model_dump(exclude={"content_digest"}),
                "model_alias": "mismatched-model",
                "resolved_model_identity": None,
            }
        )
    elif override == "prices":
        prices["model"] = "mismatched-model"
    elif override == "resolved_model":
        configuration = AssessmentConfiguration.model_validate(
            {
                **configuration.model_dump(exclude={"content_digest"}),
                "resolved_model_identity": "mismatched-model",
            }
        )
    else:
        prices.pop("model")
    configuration_path = tmp_path / "configuration.yaml"
    prices_path = tmp_path / "prices.yaml"
    output = tmp_path / "evaluation.yaml"
    write_evaluation_yaml(configuration_path, configuration.model_dump(mode="json"))
    write_evaluation_yaml(prices_path, prices)

    def unexpected_request(messages, info):
        pytest.fail("Unmatched prices dispatched a model request")

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(unexpected_request)),
    ):
        result = CliRunner().invoke(
            cli.main,
            [
                "--live",
                "--configuration",
                str(configuration_path),
                "--prices",
                str(prices_path),
                "--output",
                str(output),
                "--prepared-inputs",
                str(
                    prepared_inputs_file(
                        tmp_path, load_reviewed_fixtures(PACKAGED_FIXTURES)
                    )
                ),
            ],
        )

    assert result.exit_code == 2
    assert "matching model prices" in result.stderr
    assert not output.exists()


async def test_historical_report_without_model_prices_remains_readable(fake_run):
    saved = fake_run.model_dump(mode="json")
    saved["prices"].pop("model")

    recovered = ExtractionRun.model_validate(yaml.safe_load(yaml.safe_dump(saved)))

    assert recovered.prices.model is None
    assert recovered.configuration == fake_run.configuration
    assert summarize_extraction(recovered, reviewed(recovered)).status_errors == 0


@pytest.mark.parametrize("failure_stage", ["serialization", "replace"])
def test_failed_report_write_preserves_previous_file_and_removes_temporary_files(
    monkeypatch, tmp_path, failure_stage
):
    output = tmp_path / "evaluation.yaml"
    output.write_text("previous report\n", encoding="utf-8")
    payload = {"new_report": True}
    if failure_stage == "serialization":
        # An unsupported external payload must not truncate the previous report.
        payload = {"unserializable": object()}
        expected_error = yaml.representer.RepresenterError
    else:

        def failed_replace(self, target):
            raise OSError("Injected replacement failure")

        monkeypatch.setattr(Path, "replace", failed_replace)
        expected_error = OSError

    with pytest.raises(expected_error):
        write_evaluation_yaml(output, payload)

    assert output.read_text(encoding="utf-8") == "previous report\n"
    assert list(tmp_path.iterdir()) == [output]


@pytest.fixture(scope="module")
async def fake_run_json():
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    reference = {case.case_id: reference_span_proposal(case) for case in fixtures.cases}

    def respond(messages, info):
        payload = next(
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        data = json.loads(payload.split("\n", 1)[1])
        question = data["question_input"]["question"]["question_id"]
        for label in (
            "review_notes",
            "expected_status",
            "required_qualifiers",
            "material_gaps",
            "reference_proposal",
        ):
            assert label not in payload
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference[question].model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    with (
        isolated_question_provider(),
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        run = await measure_extraction(
            evaluation_plan(
                fixtures,
                initial_configuration(),
                TokenPrices(
                    input_per_million=0.25,
                    output_per_million=2,
                    source="test",
                    checked_on="2026-10-03",
                    model="gpt-6-luna",
                ),
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )
    return run.model_dump_json()


@pytest.fixture
def fake_run(fake_run_json):
    # Revalidate a fresh object graph so summary mutations cannot leak across tests.
    return ExtractionRun.model_validate_json(fake_run_json)


def reviewed(run):
    return ExtractionReview.model_validate(
        {
            "reviewer": "Test fixture review",
            "cases": [
                dict(
                    case_id=item.case.case_id,
                    output_digest=item.output_digest,
                    claims=[
                        dict(statement=finding.statement, supported=True)
                        for finding in item.assessment.findings
                    ],
                    qualifiers_preserved={
                        key: True for key in item.case.required_qualifiers
                    },
                    gaps_identified={key: True for key in item.case.material_gaps},
                    notes="Fixture reference retains support, qualifiers and gaps.",
                )
                for item in run.cases
            ],
        }
    )


async def test_fake_check_measures_validated_assessments_without_selecting_a_live_route(
    fake_run,
):
    # Arrange
    review = reviewed(fake_run)

    # Act
    summary = summarize_extraction(fake_run, review)

    # Assert
    assert [item.assessment.status for item in fake_run.cases] == [
        "answered",
        "partial",
        "partial",
        "insufficient_evidence",
    ]
    assert summary.retries.model_dump() == {
        "provider": 0,
        "output_validation": 0,
        "requests": 3,
    }
    assert summary.estimated_cost_usd == pytest.approx(0.000195)
    assert summary.eligible_for_initial_route is False


async def test_saved_yaml_run_recovers_the_same_input_output_review_identity(
    fake_run, tmp_path
):
    # Arrange
    saved = tmp_path / "run.yaml"

    # Act
    write_evaluation_yaml(saved, fake_run.model_dump(mode="json"))
    recovered = ExtractionRun.model_validate(load_yaml_mapping(saved))

    # Assert
    assert summarize_extraction(recovered, reviewed(fake_run)).status_errors == 0


async def test_semantic_review_exposes_dropped_qualifiers_and_missed_gaps(fake_run):
    # Arrange
    data = reviewed(fake_run).model_dump()
    data["cases"][2]["qualifiers_preserved"]["2024, operating margin, 15%"] = False
    data["cases"][2]["gaps_identified"][
        "2023 operating margin and year-over-year change"
    ] = False
    data["cases"][2]["claims"][0]["supported"] = False
    data["cases"][2]["notes"] = "Dropped period and invented the prior-year comparison."

    # Act
    summary = summarize_extraction(fake_run, ExtractionReview.model_validate(data))

    # Assert
    assert summary.missed_material_gaps.model_dump() == {"missed": 1, "required": 3}
    assert summary.qualifier_preservation.rate < 1
    assert summary.supported_claim_accuracy.rate < 1
    assert summary.citation_validity.invalid_published_passages == 0
    assert summary.unacceptable_errors == [
        "missing-prior-year: Dropped period and invented the prior-year comparison."
    ]


async def test_run_bound_rejects_before_any_provider_request():
    # Arrange
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    prices = TokenPrices(
        model="gpt-6-luna",
        input_per_million=0.1,
        output_per_million=0.5,
        source="test",
        checked_on="2026-10-03",
    )

    # Act / Assert
    with (
        models.override_allow_model_requests(False),
        pytest.raises(ValueError, match="request ceiling"),
    ):
        await measure_extraction(
            evaluation_plan(
                fixtures,
                initial_configuration(),
                prices,
                max_requests=1,
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="live",
            checkpoint=OfflineRunCheckpoint(),
        )


async def test_invalid_citations_are_recorded_as_execution_failures(
    question_provider_redis,
):
    # Arrange
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    one_case = fixtures.model_copy(update={"cases": (fixtures.cases[0],)})
    proposal = reference_span_proposal(fixtures.cases[0]).model_dump(mode="json")
    proposal["passages"][0]["span_ids"] = ["E1-S99"]

    def respond(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, proposal)],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    # Act
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        run = await measure_extraction(
            evaluation_plan(
                one_case,
                initial_configuration(),
                TokenPrices(
                    input_per_million=0.25,
                    output_per_million=2,
                    source="test",
                    checked_on="2026-10-03",
                    model="gpt-6-luna",
                ),
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )

    # Assert
    result = run.cases[0]
    assert result.assessment is None
    assert result.failure.failure_type == "malformed_output"
    assert result.failure.output_retry_count == 1
    assert result.estimated_cost_usd == pytest.approx(0.00013)


async def test_false_answered_classification_is_separate_from_citation_validity(
    question_provider_redis,
):
    # Arrange
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    case = fixtures.cases[2]
    proposal = reference_span_proposal(case).model_dump(mode="json")
    proposal.update(status="answered", missing_information=[])

    def respond(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, proposal)],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    # Act
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        run = await measure_extraction(
            evaluation_plan(
                fixtures.model_copy(update={"cases": (case,)}),
                initial_configuration(),
                TokenPrices(
                    input_per_million=0.25,
                    output_per_million=2,
                    source="test",
                    checked_on="2026-10-03",
                    model="gpt-6-luna",
                ),
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )
    review_data = reviewed(run).model_dump()
    review_data["cases"][0]["gaps_identified"] = {case.material_gaps[0]: False}
    summary = summarize_extraction(run, ExtractionReview.model_validate(review_data))

    # Assert
    assert summary.false_answered.model_dump() == {"count": 1, "non_answered_cases": 1}
    assert summary.citation_validity.accepted_exact_passages == 11
    assert summary.eligible_for_initial_route is False


async def test_zero_token_counters_do_not_claim_zero_cost(question_provider_redis):
    # Arrange
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    case = fixtures.cases[0]

    def respond(messages, info):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference_span_proposal(case).model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(details={"reasoning_tokens": 0}),
        )

    # Act
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        run = await measure_extraction(
            evaluation_plan(
                fixtures.model_copy(update={"cases": (case,)}),
                initial_configuration(),
                TokenPrices(
                    input_per_million=0.25,
                    output_per_million=2,
                    source="test",
                    checked_on="2026-10-03",
                    model="gpt-6-luna",
                ),
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )

    # Assert
    assert run.cases[0].estimated_cost_usd is None


async def test_output_review_cannot_be_reused_for_a_different_measurement(fake_run):
    # Arrange
    data = reviewed(fake_run).model_dump()
    data["cases"][0]["output_digest"] = "0" * 64

    # Act / Assert
    with pytest.raises(ValueError, match="different measured output"):
        summarize_extraction(fake_run, ExtractionReview.model_validate(data))


def test_new_question_batches_pin_the_evaluated_signed_span_policy_at_xhigh():
    """New batches use the evaluated policy with xhigh reasoning and a ten-minute timeout."""
    envelope = AssessmentEvaluationEnvelope.model_validate(
        load_yaml_mapping(
            Path(cli.__file__).parent / "benchmarks/span-12-signed-change.yaml"
        )
    )
    expected = envelope.assessment.model_dump(exclude={"content_digest"})
    expected["model_settings"]["openai_reasoning_effort"] = "xhigh"
    expected["execution_limits"]["timeout_seconds"] = 600
    # The policy was evaluated as span-assessment/v1; v2 drops only its class
    # docstring descriptions.
    expected["schema_version"] = "span-assessment/v2"
    for definition in expected["output_schema"]["$defs"].values():
        definition.pop("description")

    production = initial_configuration()

    assert production.model_dump(exclude={"content_digest"}) == expected


def test_question_configuration_uses_registered_model_settings(monkeypatch):
    # Arrange
    registered = AGENT_REGISTRY["sec_question"]
    replacement = registered.model_copy(
        update={
            "model": OpenAIResponsesModel(
                "alternative-model",
                provider=registered.model.provider,
                settings={"openai_send_reasoning_ids": False},
            ),
            "thinking": AgentThinkingLevel.HIGH,
            "max_tokens": 5_000,
            "output_retries": 0,
        }
    )
    monkeypatch.setitem(AGENT_REGISTRY, "sec_question", replacement)

    # Act
    configuration = initial_configuration()

    # Assert
    assert configuration.model_alias == "alternative-model"
    assert configuration.provider_route == "litellm/openai"
    assert configuration.model_settings == {
        "openai_send_reasoning_ids": False,
        "openai_reasoning_effort": "high",
    }
    assert configuration.execution_limits.max_output_tokens == 5_000
    assert configuration.execution_limits.output_retries == 0


async def test_factual_outputs_require_claim_review_for_every_case(fake_run):
    # Arrange
    data = reviewed(fake_run).model_dump()
    data["cases"][1]["claims"] = []

    # Act / Assert
    with pytest.raises(ValueError, match="Factual outputs require claim review"):
        summarize_extraction(fake_run, ExtractionReview.model_validate(data))


async def test_unknown_attempt_cost_retains_known_retry_usage(question_provider_redis):
    # Arrange
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    case = fixtures.cases[0]
    configuration = initial_configuration()
    requests = 0

    def respond(messages, info):
        nonlocal requests
        requests += 1
        if requests == 1:
            raise ModelHTTPError(503, model_name=configuration.model_alias)
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference_span_proposal(case).model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    # Act
    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        run = await measure_extraction(
            evaluation_plan(
                fixtures.model_copy(update={"cases": (case,)}),
                configuration,
                TokenPrices(
                    input_per_million=0.25,
                    output_per_million=2,
                    source="test",
                    checked_on="2026-10-03",
                    model="gpt-6-luna",
                ),
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )
    summary = summarize_extraction(run, reviewed(run))

    # Assert
    assert summary.estimated_cost_usd is None
    assert summary.known_cost_subtotal_usd == pytest.approx(0.000065)
    assert summary.retries.provider == 1


async def test_failed_response_checkpoint_blocks_next_case_provider_call():
    fixtures = load_reviewed_fixtures(FIXTURE_PATH)
    fixtures = fixtures.model_copy(update={"cases": fixtures.cases[:2]})
    prices = TokenPrices(
        input_per_million=0.25,
        output_per_million=2,
        source="test",
        checked_on="2026-10-03",
        model="gpt-6-luna",
    )
    checkpoint_started = asyncio.Event()
    release_checkpoint = asyncio.Event()
    dispatched = 0

    class FailingBudget(InvocationBudget):
        async def reserve_request(self, *, input_tokens, output_tokens):
            return QuestionBatchRequestReservation(uuid4(), output_tokens)

        async def reconcile_request(
            self, reservation_id, *, input_tokens, output_tokens
        ):
            return None

        async def observe(self, attempts):
            checkpoint_started.set()
            await release_checkpoint.wait()
            raise AssessmentEvaluationCheckpointError(
                "response observations were not committed"
            )

    class FailingRun(OfflineRunCheckpoint):
        def budget_for(self, case_id, phase):
            return FailingBudget()

    def respond(messages, info):
        nonlocal dispatched
        dispatched += 1
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference_span_proposal(fixtures.cases[0]).model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    with (
        isolated_question_provider(),
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        task = asyncio.create_task(
            measure_extraction(
                evaluation_plan(
                    fixtures,
                    initial_configuration(),
                    prices,
                    prepared_inputs=word_span_inputs(fixtures),
                ),
                mode="fake",
                checkpoint=FailingRun(),
            )
        )
        await asyncio.wait_for(checkpoint_started.wait(), timeout=5)
        assert dispatched == 1
        release_checkpoint.set()
        with pytest.raises(
            AssessmentEvaluationCheckpointError, match="response observations"
        ):
            await task
    assert dispatched == 1
