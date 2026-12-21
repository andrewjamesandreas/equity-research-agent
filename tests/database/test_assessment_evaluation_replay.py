"""Saved responses replay through retained policies across committed sessions."""

import json
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic_ai import models
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from evaluation.sec_extraction.checkpoint import AssessmentEvaluationCheckpoint
from evaluation.sec_extraction.frozen_run import SourceDocumentSnapshot
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import EvaluationBudget
from evaluation.sec_extraction.fixtures import (
    ReviewedFixtureSet,
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.replay import (
    replay_run,
    replay_saved_responses,
)
from evaluation.sec_extraction.cli import saved_run_records
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionModelAttempt,
    StructuredResponseObservation,
)
from evaluation.sec_extraction.evaluation_store import (
    AssessmentEvaluationRepository,
)
from sec_extraction_test_fixtures import (
    reference_span_proposal,
    saved_v1_reviewer,
    word_span_input,
)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_span_replay_of_v1_graded_run_preserves_parent_and_rejects_missing_corrupt_or_unpinned_capture(
    get_session, monkeypatch
):
    fixtures = load_reviewed_fixtures(
        Path(__file__).resolve().parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    )
    case = next(case for case in fixtures.cases if case.case_id == "supported")
    question_input = case.question_input()
    prepared = word_span_input(question_input)
    case = case.model_copy(
        update={"prepared_manifest_digest": prepared.manifest.digest}
    )
    fixtures = fixtures.model_copy(update={"cases": (case,)})
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    checkpoint = AssessmentEvaluationCheckpoint(sessions)
    prices = TokenPrices(
        input_per_million=1,
        output_per_million=1,
        source="test",
        checked_on="2026-11-16",
    )
    source = "frozen fixture"
    configuration = initial_configuration()
    proposal = reference_span_proposal(case).model_dump(mode="json")
    run_id = await checkpoint.create_run(
        fixtures,
        configuration,
        saved_v1_reviewer(configuration),
        prices,
        EvaluationBudget(max_cases=1, max_requests=6, max_estimated_cost_usd=1),
        source_documents={
            "fixture": SourceDocumentSnapshot(
                text=source, sha256=sha256(source.encode()).hexdigest()
            )
        },
        prepared_inputs={case.case_id: prepared},
    )
    now = datetime.now(timezone.utc)
    budget = checkpoint.bind(run_id).budget_for(case.case_id, "assessment")
    reservation = await budget.reserve_request(input_tokens=10, output_tokens=10)

    attempt = QuestionModelAttempt(
        attempt_id=reservation.reservation_id,
        model_request_number=1,
        request_number=1,
        provider_retry_number=0,
        outcome="response",
        started_at=now,
        completed_at=now,
        provider_latency_ms=0,
        structured_response=StructuredResponseObservation(
            tool_name="final_result",
            output_tool_call_count=1,
            arguments=json.dumps(proposal),
        ),
    )
    await budget.observe((attempt,))
    saved = await checkpoint.load(run_id)
    before = saved_run_records(saved)

    with (
        models.override_allow_model_requests(False),
        monkeypatch.context() as changed_defaults,
    ):
        changed_defaults.setattr(
            "app.services.research_jobs.question_assessment.assessment_set.initial_configuration",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("current defaults used")
            ),
        )
        replay_id = await replay_run(run_id, sessions)
    replayed = await checkpoint.load(replay_id)
    parent = await checkpoint.load(run_id)
    assert saved_run_records(parent) == before
    assert replayed.run.parent_run_id == run_id
    assert replayed.run.status == "complete"
    assert replayed.run.snapshot["provider_calls"] == 0
    response = replayed.cases[0].snapshot["measurement"]["responses"][0]
    assert response["outcome"] == "accepted"
    passage = response["assessment"]["passages"][0]
    original = next(
        item.source.content
        for item in question_input.evidence
        if item.evidence_ref == passage["evidence_ref"]
    )
    assert (
        original[passage["start_offset"] : passage["end_offset"]]
        == passage["exact_excerpt"]
    )
    async with sessions() as session:
        with pytest.raises(ValueError, match="already checkpointed"):
            await AssessmentEvaluationRepository(session).save_case(
                replay_id,
                case.case_id,
                output_digest="0" * 64,
                snapshot={},
                attempts=(),
                failed=False,
            )
    for defect, message in (
        ("capture", "truncated"),
        ("source", "checksum"),
        ("pins", "unsupported"),
        ("manifest pin", "differs from its pinned digest"),
    ):
        damaged = deepcopy(saved)
        if defect == "capture":
            damaged.attempts[0].snapshot["observation"]["structured_response"][
                "arguments_truncated"
            ] = True
        elif defect == "source":
            damaged.run.snapshot["source_documents"]["fixture"]["text"] = "changed"
        elif defect == "manifest pin":
            benchmark = damaged.run.snapshot["benchmark"]
            benchmark["cases"][0]["prepared_manifest_digest"] = "0" * 64
            damaged.run.benchmark_digest = ReviewedFixtureSet.model_validate(
                benchmark
            ).digest
        else:
            damaged.run.method_version = "retired/v0"
        with pytest.raises(ValueError, match=message):
            replay_saved_responses(damaged)

    for raw, expected in (
        ("{}", "schema_rejected"),
        (
            json.dumps(
                {
                    **proposal,
                    "passages": [
                        {**proposal["passages"][0], "evidence_ref": "FOREIGN"}
                    ],
                }
            ),
            "citation_rejected",
        ),
    ):
        rejected = deepcopy(saved)
        rejected.attempts[0].snapshot["observation"]["structured_response"][
            "arguments"
        ] = raw
        outcome = replay_saved_responses(rejected)[0].snapshot["responses"][0]
        assert outcome["outcome"] == expected
