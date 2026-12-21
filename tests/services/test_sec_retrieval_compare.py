"""Comparisons use only the baseline persisted with completed runs."""

from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from evaluation.sec_retrieval.compare import (
    compare_runs,
)
from database.documents.evaluation_models import SecRetrievalEvaluationRun


def _run(*, scenario: str, score: int) -> SecRetrievalEvaluationRun:
    return SecRetrievalEvaluationRun(
        id=uuid4(),
        identity_digest=uuid4().hex,
        status="completed",
        evaluator_version="v1",
        matching_policy_id="span_coverage",
        matching_policy_version="v1",
        inputs={
            "document_set": {"content_digest": "documents"},
            "question_set": {"content_digest": "questions"},
            "golden_set": {"content_digest": "gold"},
            "scenario": {
                "scenario_id": scenario,
                "version": "v1",
                "content_digest": scenario,
            },
        },
        policy_identities={"retrieval": {"policy_id": scenario, "rrf_k": 60}},
        aggregate_metrics=[
            {
                "k": 1,
                "evidence_requirement_recall": {"numerator": score, "denominator": 4},
                "required_evidence_recall": {"numerator": score, "denominator": 4},
                "question_success": {"numerator": score, "denominator": 4},
                "first_recovery_reciprocal_rank": {
                    "numerator": score,
                    "denominator": 4,
                },
                "evaluated_question_count": 4,
                "requirement_count": 4,
                "span_count": 4,
                "failure_count": 0,
            }
        ],
    )


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'comparison.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(SecRetrievalEvaluationRun.__table__.create)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compatible_scenarios_report_exact_policies_scores_and_deltas(sessions):
    first = _run(scenario="baseline", score=1)
    second = _run(scenario="candidate", score=3)
    first.aggregate_metrics[0]["question_success"]["percent"] = 25.0
    async with sessions() as session:
        session.add_all((first, second))
        await session.commit()
        comparison = await compare_runs(session, first.id, second.id)

    assert comparison.differing_baseline_fields == ()
    assert comparison.first.scenario_id == "baseline"
    assert comparison.second.scenario_id == "candidate"
    assert comparison.second.policies == second.policy_identities
    assert comparison.first.scores[0]["question_success"] == {
        "numerator": 1,
        "denominator": 4,
        "decimal": 0.25,
    }
    assert comparison.score_deltas == (
        {
            "k": 1,
            "evidence_requirement_recall": {
                "numerator": 1,
                "denominator": 2,
                "decimal": 0.5,
            },
            "required_evidence_recall": {
                "numerator": 1,
                "denominator": 2,
                "decimal": 0.5,
            },
            "question_success": {
                "numerator": 1,
                "denominator": 2,
                "decimal": 0.5,
            },
            "first_recovery_reciprocal_rank": {
                "numerator": 1,
                "denominator": 2,
                "decimal": 0.5,
            },
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "field"),
    [
        ("document_set", "document_set_digest"),
        ("question_set", "question_set_digest"),
        ("golden_set", "golden_set_digest"),
        ("evaluator", "evaluator_version"),
        ("matching_id", "matching_policy_id"),
        ("matching_version", "matching_policy_version"),
        ("k", "k_values"),
    ],
)
async def test_changed_baseline_reports_scores_without_delta(sessions, change, field):
    first = _run(scenario="baseline", score=1)
    second = _run(scenario="candidate", score=3)
    if change in ("document_set", "question_set", "golden_set"):
        second.inputs = deepcopy(second.inputs)
        second.inputs[change]["content_digest"] = "changed"
    elif change == "evaluator":
        second.evaluator_version = "v2"
    elif change == "matching_id":
        second.matching_policy_id = "other"
    elif change == "matching_version":
        second.matching_policy_version = "v2"
    else:
        second.aggregate_metrics = deepcopy(second.aggregate_metrics)
        second.aggregate_metrics[0]["k"] = 5
    async with sessions() as session:
        session.add_all((first, second))
        await session.commit()
        comparison = await compare_runs(session, first.id, second.id)
    assert comparison.differing_baseline_fields == (field,)
    assert comparison.score_deltas is None
    assert comparison.first.scores and comparison.second.scores


@pytest.mark.asyncio
async def test_different_cutoff_sets_compare_their_shared_k(sessions):
    first = _run(scenario="baseline", score=1)
    second = _run(scenario="candidate", score=1)
    first_at_ten = deepcopy(first.aggregate_metrics[0])
    first_at_ten["k"] = 10
    second.aggregate_metrics[0]["k"] = 10
    first.aggregate_metrics.append(first_at_ten)
    async with sessions() as session:
        session.add_all((first, second))
        await session.commit()
        comparison = await compare_runs(session, first.id, second.id)

    assert comparison.differing_baseline_fields == ("k_values",)
    assert comparison.score_deltas == (
        {
            "k": 10,
            **{
                field: {"numerator": 0, "denominator": 1, "decimal": 0.0}
                for field in (
                    "evidence_requirement_recall",
                    "required_evidence_recall",
                    "question_success",
                    "first_recovery_reciprocal_rank",
                )
            },
        },
    )


@pytest.mark.asyncio
async def test_every_baseline_difference_is_reported(sessions):
    first = _run(scenario="baseline", score=1)
    second = _run(scenario="candidate", score=3)
    second.inputs = deepcopy(second.inputs)
    for name in ("document_set", "question_set", "golden_set"):
        second.inputs[name]["content_digest"] = "changed"
    second.evaluator_version = "v2"
    second.matching_policy_version = "v2"
    async with sessions() as session:
        session.add_all((first, second))
        await session.commit()
        comparison = await compare_runs(session, first.id, second.id)
    assert comparison.differing_baseline_fields == (
        "document_set_digest",
        "question_set_digest",
        "golden_set_digest",
        "matching_policy_version",
        "evaluator_version",
    )
    assert comparison.score_deltas is None


@pytest.mark.asyncio
async def test_incomplete_run_cannot_be_compared(sessions):
    first = _run(scenario="baseline", score=1)
    second = _run(scenario="candidate", score=3)
    second.status = "failed"
    async with sessions() as session:
        session.add_all((first, second))
        await session.commit()
        with pytest.raises(ValueError, match="not a completed evaluation"):
            await compare_runs(session, first.id, second.id)
