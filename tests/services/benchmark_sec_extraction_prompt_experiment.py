"""Prompt-only evaluation through the frozen run and saved comparison paths."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import async_sessionmaker
from sec_extraction_test_fixtures import evaluation_plan

from evaluation.sec_extraction import cli, run
from evaluation.sec_extraction.benchmark_bundle import (
    DEFAULT_BUNDLE_DIR,
)
from evaluation.sec_extraction.checkpoint import (
    AssessmentEvaluationCheckpoint,
)
from evaluation.sec_extraction.comparison import (
    compare_saved_runs,
)
from evaluation.sec_extraction.configuration import (
    load_assessment_evaluation_configuration,
)
from evaluation.sec_extraction.plan import recover_prepared_case_input
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import CaseMeasurement
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.prompt_experiment import (
    SIGNED_CHANGE_INSTRUCTIONS,
)
from app.services.research_jobs.question_assessment import (
    agent as question_agent_module,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.config.strict_yaml_loader import load_yaml_mapping

BENCHMARKS = Path(run.__file__).parent / "benchmarks"
INCIDENT = "q01-annual-product-revenue-mix-10k"
REGIONAL = "aapl-greater-china-sales-change"
FALSE_SUMMARY = "Sales increased across all categories."


def test_prompt_preflight_reports_both_stage_ceilings_and_the_signed_instruction():
    result = CliRunner().invoke(cli.main, ["prompt-preflight"])

    assert result.exit_code == 0, result.output
    report = yaml.safe_load(result.output)
    assert len(report["case_ids"]) == 12
    assert report["case_ids"][0] == INCIDENT
    assert report["bounds"]["assessment"]["invocations"] == 24
    assert report["bounds"]["assessment"]["max_requests"] == 72
    assert report["bounds"]["review"]["invocations"] == 24
    assert report["bounds"]["review"]["max_requests"] == 72
    assert report["bounds"]["calibration"]["invocations"] == 4
    assert report["bounds"]["review"]["max_estimated_cost_usd"] > 0
    assert report["live_grader_calibration"] == "pending"
    assert "+" + SIGNED_CHANGE_INSTRUCTIONS in report["instruction_diff"]


def _packet(messages):
    part = next(
        part
        for message in messages
        for part in message.parts
        if isinstance(part, UserPromptPart)
    )
    return json.loads(part.content.split("\n", 1)[1])


def _response(info, proposal):
    return ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, proposal)],
        usage=RequestUsage(input_tokens=200, output_tokens=100),
        model_name="gpt-6-luna",
    )


def _span_proposal(case, evidence, candidate):
    proposal = case.reference_proposal.model_dump(mode="json")
    spans = {
        item["evidence_ref"]: [span for span in item["segments"] if span["selectable"]]
        for item in evidence
    }
    proposal["passages"] = [
        {
            "passage_ref": passage["passage_ref"],
            "evidence_ref": passage["evidence_ref"],
            "span_ids": [spans[passage["evidence_ref"]][0]["span_id"]],
        }
        for passage in proposal["passages"]
    ]
    if case.case_id == INCIDENT:
        findings = proposal["findings"]
        proposal["answer"] = " ".join(item["statement"] for item in findings)
        if not candidate:
            proposal["answer"] += " " + FALSE_SUMMARY
            findings[3]["statement"] = (
                "Wearables sales were $35,577 million in 2026 versus $35,686 million in 2025."
            )
    elif case.case_id == REGIONAL:
        if candidate:
            proposal["findings"][0]["statement"] = "Greater China net sales fell."
        else:
            proposal["findings"][0]["statement"] += " Sales fell by $2,575 million."
    return proposal


def _review_proposal(packet):
    assessment = packet["assessment"]
    answer = assessment["answer"]
    findings = []
    for item in assessment["findings"]:
        change = "not_applicable"
        if "Wearables sales were" in item["statement"]:
            change = "missing"
        elif "fell by" in item["statement"] or "rose by" in item["statement"]:
            change = "correct"
        findings.append(
            {
                "finding_id": item["finding_id"],
                "support": "supported",
                "evidence_excerpt_ids": item["excerpt_ids"],
                "unrelated_excerpt_ids": [],
                "direction": change,
                "delta": change,
                "reason": "Simulated rubric finding verdict.",
            }
        )
    issues = []
    if answer and FALSE_SUMMARY in answer:
        issues.append(
            {
                "clause": FALSE_SUMMARY,
                "support": "contradicted",
                "finding_ids": [findings[3]["finding_id"]],
                "reason": "Wearables sales declined.",
            }
        )
    return {
        "findings": findings,
        "answer": {
            "coverage": "complete" if answer else "not_applicable",
            "issues": issues,
            "reason": "Simulated rubric answer verdict.",
        },
        "qualifiers": [
            {"key": key, "satisfied": True, "reason": "Reported."}
            for key in packet["required_qualifiers"]
        ],
        "gaps": [
            {"key": key, "satisfied": True, "reason": "Acknowledged."}
            for key in packet["material_gaps"]
        ],
        "notes": "Fake-model integration test.",
    }


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_saved_prompt_comparison_scores_all_twelve_cases_and_penalises_omissions(
    get_session, question_provider_redis, monkeypatch, tmp_path
):
    fixtures = load_reviewed_fixtures(DEFAULT_BUNDLE_DIR / "fixtures-span-12.yaml")
    cases = {case.case_id: case for case in fixtures.cases}
    questions = {
        case.question_input().question.question_id: case for case in fixtures.cases
    }
    raw = load_yaml_mapping(DEFAULT_BUNDLE_DIR / "span-12-prepared.json")
    prepared = {
        key: recover_prepared_case_input(case, raw[key]) for key, case in cases.items()
    }
    prices = TokenPrices.model_validate(load_yaml_mapping(BENCHMARKS / "prices.yaml"))
    checkpoint = AssessmentEvaluationCheckpoint(
        async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    )
    calls = {"assessment": 0, "review": 0}
    local_states = {}

    def save_local_state(path, payload):
        local_states[path.name] = payload["state"]

    def assessor(messages, info):
        calls["assessment"] += 1
        assert info.model_settings["openai_reasoning_effort"] == "low"
        packet = _packet(messages)["question_input"]
        case = questions[packet["question"]["question_id"]]
        assert "numeric_answer_key" not in packet
        return _response(
            info,
            _span_proposal(
                case,
                packet["evidence"],
                SIGNED_CHANGE_INSTRUCTIONS in info.instructions,
            ),
        )

    def grader(messages, info):
        calls["review"] += 1
        assert info.model_settings["openai_reasoning_effort"] == "high"
        return _response(info, _review_proposal(_packet(messages)))

    def fake_model(config):
        # Both stages resolve their model here; only the assessor's is an
        # AssessmentConfiguration.
        respond = assessor if isinstance(config, AssessmentConfiguration) else grader
        return FunctionModel(
            respond, model_name=config.model_alias, settings=config.model_settings
        )

    monkeypatch.setattr(question_agent_module, "question_model", fake_model)
    monkeypatch.setattr(run, "write_evaluation_yaml", save_local_state)
    saved = []
    with models.override_allow_model_requests(False):
        for filename in ("span-12-control.yaml", "span-12-signed-change.yaml"):
            config, envelope = load_assessment_evaluation_configuration(
                BENCHMARKS / filename
            )
            assert envelope is not None
            report = await run.evaluate_extraction(
                evaluation_plan(
                    fixtures,
                    config,
                    prices,
                    max_cases=envelope.max_cases,
                    max_requests=envelope.max_requests,
                    max_estimated_cost_usd=envelope.max_estimated_cost_usd,
                    envelope=envelope,
                    prepared_inputs=prepared,
                ),
                tmp_path / filename,
                checkpoint=checkpoint,
            )
            assert report.state == "complete", report.summary
            saved.append(await checkpoint.load(report.run_id))
        first, second = saved
        assert first is not None and second is not None
        result = compare_saved_runs(first, second, mode="prompt_only")
        assert result == compare_saved_runs(first, second, mode="prompt_only")

    assert calls == {"assessment": 24, "review": 24}
    assert local_states == {
        "span-12-control.yaml": "complete",
        "span-12-signed-change.yaml": "complete",
    }
    assert [pair["case_id"] for pair in result["pairs"]] == list(cases)
    pairs = {pair["case_id"]: pair for pair in result["pairs"]}
    incident = pairs[INCIDENT]
    assert incident["changes"]["primary"] == "improved"
    assert incident["changes"]["derived_deltas"] == "improved"
    assert incident["changes"]["answer_contradictions"] == "improved"
    assert incident["first"]["cost_time"]["observed_requests"] == 2
    assert pairs[REGIONAL]["changes"]["primary"] == "regressed"
    assert result["prompt_experiment"]["live_grader_calibration"] == "unverified"

    # Preserve omissions and an incomplete grader outcome in the case denominator.
    unavailable = replace(
        second,
        reviews=tuple(
            item for item in second.reviews if item.case_record_id != second.cases[0].id
        ),
    )
    incomplete = compare_saved_runs(first, unavailable, mode="prompt_only")
    assert incomplete["pairs"][0]["changes"]["primary"] == "unavailable"
    assert incomplete["runs"][1]["summary"]["primary_result"]["selected"] == 12

    changed = deepcopy(second)
    changed.run.snapshot["budget"]["max_requests"] += 1
    with pytest.raises(ValueError, match="differs from its prompt envelope"):
        compare_saved_runs(first, changed, mode="prompt_only")

    unaudited = deepcopy(unavailable)
    row = unaudited.cases[0]
    raw_measurement = row.snapshot["measurement"]
    raw_measurement.pop("output_digest")
    raw_measurement["audit"] = None
    measurement = CaseMeasurement.model_validate(raw_measurement)
    row.output_digest = measurement.output_digest
    row.snapshot["measurement"] = measurement.model_dump(mode="json")
    with pytest.raises(ValueError, match="successful assessment audit differs"):
        compare_saved_runs(first, unaudited, mode="prompt_only")
