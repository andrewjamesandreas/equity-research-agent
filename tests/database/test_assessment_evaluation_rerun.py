"""Saved reruns use frozen settings and independent committed checkpoints."""

import copy
import json
from pathlib import Path
from hashlib import sha256

import pytest
import httpx
from sqlalchemy import func, select
from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import async_sessionmaker
from sec_extraction_test_fixtures import (
    isolated_question_provider,
    reference_span_proposal,
    saved_v1_reviewer,
    supported_finding_review,
    word_span_inputs,
)

from evaluation.sec_extraction import plan, run
from evaluation.sec_extraction.checkpoint import AssessmentEvaluationCheckpoint
from evaluation.sec_extraction.frozen_run import SourceDocumentSnapshot
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
    review_configuration,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import EvaluationBudget
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.rerun import (
    preflight_rerun,
    rerun_saved_evaluation,
)
from evaluation.sec_extraction.review_contract import finding_review_agent
from database.documents.assessment_evaluation_models import AssessmentEvaluationRun
from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_rerun_creates_linked_experiment_from_saved_settings_and_rejects_incompatible_inputs_before_calls(
    get_session, tmp_path, monkeypatch
):
    fixture_path = (
        Path(__file__).resolve().parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    )
    fixtures = load_reviewed_fixtures(fixture_path)
    case = next(case for case in fixtures.cases if case.case_id == "supported")
    fixtures = fixtures.model_copy(update={"cases": (case,)})
    configuration = candidate_configuration()
    reviewer = review_configuration(configuration)
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    checkpoint = AssessmentEvaluationCheckpoint(sessions)

    source = fixture_path.read_text()
    parent_id = await checkpoint.create_run(
        fixtures,
        configuration,
        reviewer,
        TokenPrices(
            input_per_million=0.1,
            output_per_million=0.5,
            source="test",
            checked_on="2026-11-16",
            model=configuration.model_alias,
        ),
        EvaluationBudget(max_cases=1, max_requests=6, max_estimated_cost_usd=0.1),
        source_documents={
            "fixtures": SourceDocumentSnapshot(
                text=source, sha256=sha256(source.encode()).hexdigest()
            )
        },
        prepared_inputs=word_span_inputs(fixtures),
    )
    parent = await checkpoint.load(parent_id)
    original_snapshot = copy.deepcopy(parent.run.snapshot)
    provider_calls = []
    checked_routes = []

    def changed_defaults(*args):
        raise AssertionError("Current defaults must not be loaded")

    monkeypatch.setattr(plan, "review_configuration", changed_defaults)
    monkeypatch.setattr(run, "candidate_configuration", changed_defaults)

    async def routes(configurations):
        checked_routes.extend(configurations)

    def response(messages, info):
        provider_calls.append("assessment")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference_span_proposal(case).model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
            model_name=configuration.model_alias,
        )

    def review(messages, info):
        provider_calls.append("review")
        payload = next(
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        data = json.loads(payload.split("\n", 1)[1])
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, supported_finding_review(data))
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
            model_name=configuration.model_alias,
        )

    with (
        isolated_question_provider(),
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(response)),
        finding_review_agent.override(model=FunctionModel(review)),
    ):
        report = await rerun_saved_evaluation(
            parent_id,
            tmp_path / "rerun.yaml",
            checkpoint=checkpoint,
            check_routes=routes,
        )

    child = await checkpoint.load(report.run_id)
    unchanged_parent = await checkpoint.load(parent_id)
    assert report.run_id != parent_id
    assert child.run.parent_run_id == parent_id
    assert report.state == "complete"
    assert report.run.configuration == configuration
    assert report.review_configuration == reviewer
    assert checked_routes == [configuration, reviewer]
    assert provider_calls == ["assessment", "review"]
    assert child.attempts and child.reviews
    assert child.run.snapshot["rerun"]["requested_models"] == [
        configuration.model_alias,
        reviewer.model_alias,
    ]
    assert unchanged_parent.run.snapshot == original_snapshot

    for corrupt, expected in (
        ("packages", "dependency pydantic differs from saved version"),
        ("source_documents", "checksum"),
        ("review_configuration", "v1 grader is retired"),
        ("assessment_configuration", "schema or validator"),
    ):
        parent.run.snapshot = copy.deepcopy(original_snapshot)
        if corrupt == "packages":
            parent.run.snapshot[corrupt]["pydantic"] = "retired-version"
        elif corrupt == "source_documents":
            parent.run.snapshot[corrupt]["fixtures"]["text"] += "changed"
        elif corrupt == "review_configuration":
            parent.run.snapshot[corrupt] = saved_v1_reviewer(configuration).model_dump(
                mode="json"
            )
        else:
            config = parent.run.snapshot[corrupt]
            config.pop("content_digest")
            config["validator_version"] = "retired/v9"
            pinned = AssessmentConfiguration.model_validate(config)
            parent.run.snapshot[corrupt] = pinned.model_dump(mode="json")
            parent.run.configuration_digest = pinned.content_digest
        with pytest.raises(ValueError, match=expected):
            preflight_rerun(parent)
    assert provider_calls == ["assessment", "review"]

    parent.run.configuration_digest = configuration.content_digest

    requested_urls = []

    def upstream_denied(request):
        requested_urls.append(str(request.url))
        assert request.method == "GET"
        if request.url.host == "api.openai.com":
            return httpx.Response(403, json={"error": "model access denied"})
        return httpx.Response(200, json={"data": [{"id": configuration.model_alias}]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(upstream_denied), **kwargs
        ),
    )
    with pytest.raises(ValueError, match="upstream account access"):
        await rerun_saved_evaluation(
            parent_id,
            tmp_path / "unavailable.yaml",
            checkpoint=checkpoint,
        )
    assert len(requested_urls) == 2
    assert (
        requested_urls[-1]
        == f"https://api.openai.com/v1/models/{configuration.resolved_model_identity}"
    )
    assert provider_calls == ["assessment", "review"]
    assert not (tmp_path / "unavailable.yaml").exists()
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(AssessmentEvaluationRun)
            )
            == 2
        )
