"""Finding and answer review through the real bounded evaluation path."""

import json
from pathlib import Path
from uuid import UUID

import pytest
from pydantic_ai import models
from pydantic_ai.exceptions import AgentRunError, ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import async_sessionmaker

from evaluation.sec_extraction import (
    run as evaluation_run,
)
from evaluation.sec_extraction.checkpoint import (
    AssessmentEvaluationCheckpoint,
)
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    review_configuration,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import CaseMeasurement, EvaluationBudget
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
    resolve_reference,
)
from evaluation.common.output import (
    write_evaluation_yaml,
)
from evaluation.sec_extraction.review_contract import finding_review_agent
from evaluation.sec_extraction.reviewer import (
    render_review_prompt,
    run_review_agent,
)
from evaluation.sec_extraction.review_controls import (
    prepare_review_controls,
)
from evaluation.sec_extraction.integrity import check_saved_run
from evaluation.sec_extraction.run import (
    calibrate_review,
    prepare_review_calibration,
    resume_extraction,
)
from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.question_assessment.provider_capacity import (
    ProviderCapacityUnavailable,
)
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.contracts import (
    assess_empty_evidence,
)
from app.config.strict_yaml_loader import load_yaml_mapping


GRADER = review_configuration(candidate_configuration())
PRICES = TokenPrices(
    model="gpt-6-luna",
    input_per_million=0.1,
    output_per_million=0.5,
    source="test prices",
    checked_on="2026-11-18",
)
BOUNDS = EvaluationBudget(max_cases=4, max_requests=12, max_estimated_cost_usd=0.1)


def _packet(messages):
    content = next(
        part.content
        for message in messages
        for part in message.parts
        if isinstance(part, UserPromptPart)
    )
    packet = json.loads(content.split("\n", 1)[1])
    assert "case_id" not in packet
    return packet


def _scenario(packet):
    findings = packet["assessment"]["findings"]
    if not findings:
        return "empty"
    wearables = findings[1]
    if len(wearables["excerpt_ids"]) == 1:
        return "aapl-units-only"
    if "35,577 million in 2025" in wearables["statement"]:
        return "aapl-swapped-years"
    if "fell by $109 million" in wearables["statement"]:
        return "aapl-corrected"
    return "aapl-original"


def _verdict(packet):
    assessment = packet["assessment"]
    case_id = _scenario(packet)
    findings = [
        {
            "finding_id": item["finding_id"],
            "support": "supported",
            "evidence_excerpt_ids": item["excerpt_ids"],
            "unrelated_excerpt_ids": [],
            "direction": "correct",
            "delta": "correct",
            "reason": "Confirmed by the row, year header and units.",
        }
        for item in assessment["findings"]
    ]
    if findings and case_id != "aapl-corrected":
        wearables = findings[1]
        wearables["direction"] = "missing"
        wearables["delta"] = "missing"
        if case_id == "aapl-units-only":
            wearables["support"] = "insufficient"
            wearables["evidence_excerpt_ids"] = []
            wearables["direction"] = "not_applicable"
            wearables["delta"] = "not_applicable"
        elif case_id == "aapl-swapped-years":
            wearables["support"] = "contradicted"
    issues = []
    if assessment["answer"] and case_id != "aapl-corrected":
        issues.append(
            {
                "clause": assessment["answer"],
                "support": "contradicted",
                "finding_ids": [findings[0]["finding_id"]],
                "reason": "iPad sales declined.",
            }
        )
    return {
        "findings": findings,
        "answer": {
            "coverage": "complete" if assessment["answer"] else "not_applicable",
            "issues": issues,
            "reason": "Reviewed the actual answer.",
        },
        "qualifiers": [
            {"key": key, "satisfied": True, "reason": "Retained."}
            for key in packet["required_qualifiers"]
        ],
        "gaps": [
            {"key": key, "satisfied": True, "reason": "Identified."}
            for key in packet["material_gaps"]
        ],
        "notes": "Simulated review protocol.",
    }


def _response(info, verdict):
    return ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, verdict)],
        usage=RequestUsage(input_tokens=100, output_tokens=20),
        model_name="gpt-6-luna",
    )


async def test_review_calibration_reuses_completed_verdicts_after_interruption(
    question_provider_redis, tmp_path
):
    output = tmp_path / "calibration.yaml"
    seen = []

    def fail_assessment(messages, info):
        pytest.fail("Review calibration dispatched an assessor")

    def review(messages, info):
        data = _packet(messages)
        seen.append(_scenario(data))
        assert GRADER.instructions == info.instructions
        if seen == ["aapl-original", "aapl-units-only"]:
            raise ModelHTTPError(400, model_name=GRADER.model_alias)
        return _response(info, _verdict(data))

    with (
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(fail_assessment)),
        finding_review_agent.override(model=FunctionModel(review)),
    ):
        failed = await calibrate_review(GRADER, PRICES, BOUNDS, output)
        assert failed.state == "review_incomplete"
        recovered = await resume_extraction(output)

    assert seen == [
        "aapl-original",
        "aapl-units-only",
        "aapl-units-only",
        "aapl-swapped-years",
        "aapl-corrected",
    ]
    assert recovered.state == "complete"
    assert recovered.run == failed.run
    assert recovered.review is not None
    assert failed.review is not None
    assert recovered.review.cases[0] == failed.review.cases[0]
    first = recovered.review.cases[0]
    assert first.output_digest == recovered.run.cases[0].output_digest
    assert first.finding_and_answer is not None
    assert first.finding_and_answer.findings[1].direction == "missing"
    assert first.finding_and_answer.findings[1].delta == "missing"
    assert first.finding_and_answer.answer.issues[0].support == "contradicted"
    assert recovered.summary is not None
    assert all(item.matched for item in recovered.summary.review_calibration.values())


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_durable_resume_checks_reviewer_pin_and_recovers_verdict_ahead_of_local_file(
    get_session, question_provider_redis, monkeypatch, tmp_path
):
    checkpoint = AssessmentEvaluationCheckpoint(
        async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    )
    output = tmp_path / "calibration.yaml"
    dispatched = []

    def review(messages, info):
        packet = _packet(messages)
        dispatched.append(_scenario(packet))
        return _response(info, _verdict(packet))

    def interrupt_last_local_write(path, payload):
        if len(payload["review_executions"]) == 4:
            raise OSError("Lost local write after review checkpoint")
        write_evaluation_yaml(path, payload)

    with (
        models.override_allow_model_requests(False),
        finding_review_agent.override(model=FunctionModel(review)),
        monkeypatch.context() as patch,
    ):
        patch.setattr(
            evaluation_run, "write_evaluation_yaml", interrupt_last_local_write
        )
        with pytest.raises(OSError, match="Lost local write"):
            await calibrate_review(
                GRADER, PRICES, BOUNDS, output, checkpoint=checkpoint
            )

    payload = load_yaml_mapping(output)
    assert len(payload["review_executions"]) == 3
    assert len(payload["review_reservations"]) == 1
    assert len(dispatched) == 4
    lagging = await checkpoint.load(UUID(payload["run_id"]))
    assert lagging is not None
    assert check_saved_run(lagging)["resume_ready"] is True
    alternate = GRADER.model_dump(exclude={"content_digest"})
    alternate["model_settings"]["openai_reasoning_effort"] = "medium"
    changed_grader = ModelConfiguration.model_validate(alternate)
    tampered = {
        **payload,
        "review_configuration": changed_grader.model_dump(mode="json"),
    }
    write_evaluation_yaml(output, tampered)
    with models.override_allow_model_requests(False):
        with pytest.raises(
            ValueError, match="review_configuration differs from the durable"
        ):
            await resume_extraction(output, checkpoint=checkpoint)
        write_evaluation_yaml(output, payload)
        recovered = await resume_extraction(output, checkpoint=checkpoint)

    assert len(dispatched) == 4
    assert recovered.state == "complete"
    assert len(recovered.review_executions) == 4
    assert recovered.review_reservations == ()
    assert recovered.run_id is not None
    saved = await checkpoint.load(recovered.run_id)
    assert saved is not None
    assert saved.run.status == "complete"
    assert len(saved.reviews) == 4


@pytest.mark.parametrize(
    "invalid",
    ["foreign_excerpt", "unknown_excerpt", "missing", "duplicate", "unknown_finding"],
)
async def test_finding_reviewer_rejects_verdicts_outside_actual_finding_links(
    invalid, question_provider_redis
):
    _, measurements, _ = prepare_review_controls()
    unit_only = measurements[1]

    def invalid_review(messages, info):
        packet = _packet(messages)
        verdict = _verdict(packet)
        first, second = verdict["findings"]
        if invalid == "foreign_excerpt":
            second["evidence_excerpt_ids"] = [first["evidence_excerpt_ids"][-1]]
        elif invalid == "unknown_excerpt":
            second["evidence_excerpt_ids"] = [str(UUID(int=22))]
        elif invalid == "missing":
            verdict["findings"].pop()
        elif invalid == "duplicate":
            verdict["findings"].append(first)
        elif invalid == "unknown_finding":
            verdict["answer"]["issues"][0]["finding_ids"] = [str(UUID(int=23))]
        return _response(info, verdict)

    with (
        models.override_allow_model_requests(False),
        finding_review_agent.override(model=FunctionModel(invalid_review)),
    ):
        execution = await run_review_agent(unit_only, GRADER)

    assert execution.verdict is None
    assert execution.failure is not None
    assert execution.failure.failure_type == "malformed_output"
    assert execution.output_retry_count == 1


@pytest.mark.parametrize(
    "error, failure_type",
    [
        (
            ProviderCapacityUnavailable("Shared admission unavailable"),
            "provider_failure",
        ),
        (AgentRunError("Agent run stopped"), "malformed_output"),
    ],
)
async def test_finding_reviewer_classifies_call_failures_like_the_question_agent(
    error, failure_type, question_provider_redis
):
    _, measurements, _ = prepare_review_controls()

    def failing_review(messages, info):
        raise error

    with (
        models.override_allow_model_requests(False),
        finding_review_agent.override(model=FunctionModel(failing_review)),
    ):
        execution = await run_review_agent(measurements[0], GRADER)

    assert execution.verdict is None
    assert execution.failure is not None
    assert (
        execution.failure.failure_type,
        execution.failure.error_type,
        execution.failure.message,
    ) == (failure_type, type(error).__name__, str(error))


def test_compact_packet_deduplicates_shared_excerpts_and_preflights_byte_limit():
    _, measurements, _ = prepare_review_controls()
    case = measurements[0].case
    sentinel = "Unused source text."
    enlarged = case.model_copy(
        update={"evidence": (case.evidence[0] + sentinel * 1000,)}
    )
    question_input = enlarged.question_input()
    measurement = CaseMeasurement(
        case=enlarged,
        input=question_input,
        assessment=resolve_reference(question_input, enlarged.reference_proposal),
        elapsed_ms=0,
    )

    prompt = render_review_prompt(measurement, GRADER)
    packet = json.loads(prompt.split("\n", 1)[1])
    grader_config = GRADER.model_dump(exclude={"content_digest"})
    grader_config["execution_limits"]["max_input_bytes"] = 512
    limited = ModelConfiguration.model_validate(grader_config)

    assert sentinel not in prompt
    first, second = packet["assessment"]["findings"]
    shared = set(first["excerpt_ids"]) & set(second["excerpt_ids"])
    assert {packet["excerpts"][key] for key in shared} == {
        "dollars in millions",
        "2026 | | Change | | 2025 | | Change | | 2024",
    }
    assert prompt.count("dollars in millions") == 1
    with pytest.raises(ValueError, match="the pinned limit is 512 bytes"):
        prepare_review_calibration(limited, PRICES, BOUNDS)


async def test_empty_assessment_is_not_a_false_answer(question_provider_redis):
    fixture = (
        Path(__file__).resolve().parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    )
    case = next(
        case for case in load_reviewed_fixtures(fixture).cases if not case.evidence
    )
    question_input = case.question_input()
    measurement = CaseMeasurement(
        case=case,
        input=question_input,
        assessment=assess_empty_evidence(question_input),
        elapsed_ms=0,
    )

    def reviewer(messages, info):
        packet = _packet(messages)
        assert "assessment_rationale" not in packet["assessment"]
        return _response(info, _verdict(packet))

    with (
        models.override_allow_model_requests(False),
        finding_review_agent.override(model=FunctionModel(reviewer)),
    ):
        execution = await run_review_agent(measurement, GRADER)

    assert execution.verdict is not None
    assert execution.verdict.finding_and_answer is not None
    assert execution.verdict.finding_and_answer.findings == ()
    assert execution.verdict.finding_and_answer.answer.coverage == "not_applicable"
    assert execution.verdict.finding_and_answer.answer.issues == ()
