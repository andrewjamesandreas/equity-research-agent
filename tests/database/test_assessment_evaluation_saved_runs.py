"""Saved evaluation inspection and prerequisite checks across sessions."""

import asyncio
import json
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic_ai import models
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment import citations
from evaluation.sec_extraction import cli
from evaluation.sec_extraction.checkpoint import AssessmentEvaluationCheckpoint
from evaluation.sec_extraction.frozen_run import SourceDocumentSnapshot
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    review_configuration,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import CaseMeasurement, EvaluationBudget
from evaluation.sec_extraction.fixtures import (
    resolve_reference,
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.reviewer import review_request_snapshot
from app.config.strict_yaml_loader import load_yaml_mapping
from sec_extraction_test_fixtures import word_span_inputs


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
def test_saved_run_cli_round_trip_reports_replay_and_resume_prerequisites(
    get_session, monkeypatch, tmp_path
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

    async def test_get_db():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(cli, "get_db", test_get_db)
    source_text = "frozen source"
    run_id = asyncio.run(
        checkpoint.create_run(
            fixtures,
            assessment,
            reviewer,
            prices,
            EvaluationBudget(max_cases=1, max_requests=6, max_estimated_cost_usd=1),
            source_documents={
                "fixture": SourceDocumentSnapshot(
                    text=source_text, sha256=sha256(source_text.encode()).hexdigest()
                )
            },
            prepared_inputs=word_span_inputs(fixtures),
        )
    )
    runner = CliRunner()

    with models.override_allow_model_requests(False):
        inspected = runner.invoke(
            cli.main, ["inspect", str(run_id), "--format", "json"]
        )
        checked = runner.invoke(cli.main, ["check", str(run_id)])
        export_path = tmp_path / "saved.json"
        exported = runner.invoke(
            cli.main,
            ["export", str(run_id), "--output", str(export_path), "--format", "json"],
        )

    assert inspected.exit_code == checked.exit_code == exported.exit_code == 0
    saved = json.loads(inspected.output)
    assert saved == json.loads(export_path.read_text(encoding="utf-8"))
    assert saved["run"]["snapshot"][
        "assessment_configuration"
    ] == assessment.model_dump(mode="json")
    assert saved["cases"][0]["snapshot"]["input"] == fixtures.cases[
        0
    ].question_input().model_dump(mode="json")
    assert json.loads(checked.output)["valid"] is True

    case = fixtures.cases[0]
    question_input = case.question_input()
    measurement = CaseMeasurement(
        case=case,
        input=question_input,
        assessment=resolve_reference(question_input, case.reference_proposal),
        elapsed_ms=1,
    )
    asyncio.run(checkpoint.bind(run_id).save_case(measurement))
    with models.override_allow_model_requests(False):
        replay_check = runner.invoke(
            cli.main, ["check", str(run_id), "--require", "replay"]
        )
        resume_check = runner.invoke(
            cli.main, ["check", str(run_id), "--require", "resume"]
        )
    assert replay_check.exit_code == 1
    replay_result = json.loads(replay_check.output)
    assert replay_result["valid"] is True
    assert "committed assessment attempts" in " ".join(
        replay_result["replay_missing_prerequisites"]
    )
    # No review is open, so resume recovery would accept this run.
    assert resume_check.exit_code == 0, resume_check.output
    assert json.loads(resume_check.output)["resume_ready"] is True

    asyncio.run(
        checkpoint.bind(run_id).save_review_request(
            case.case_id,
            measurement.output_digest,
            review_request_snapshot(measurement, reviewer),
        )
    )
    asyncio.run(
        checkpoint.bind(run_id)
        .budget_for(case.case_id, "review")
        .reserve_request(input_tokens=100, output_tokens=100)
    )
    with models.override_allow_model_requests(False):
        open_review_check = runner.invoke(
            cli.main, ["check", str(run_id), "--require", "resume"]
        )
    assert open_review_check.exit_code == 1
    assert json.loads(open_review_check.output)["resume_missing_prerequisites"] == [
        "An unfinished durable review invocation requires reconciliation"
    ]
    with (
        monkeypatch.context() as policy_check,
        models.override_allow_model_requests(False),
    ):

        def unsupported_policy(configuration):
            raise ValueError("Retained citation implementation is unavailable")

        policy_check.setattr(citations, "answer_form", unsupported_policy)
        unsupported = runner.invoke(
            cli.main, ["check", str(run_id), "--require", "replay"]
        )
    assert unsupported.exit_code == 1
    assert (
        "installed citation components and schema"
        in json.loads(unsupported.output)["replay_missing_prerequisites"]
    )
