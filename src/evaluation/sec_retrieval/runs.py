"""Persist SEC retrieval evaluation runs and read their saved snapshots.

Saved runs are reused by identity digest and read by comparisons, so the
snapshot layout and fraction encoding here must not change.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from enum import StrEnum
from fractions import Fraction
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_jobs.sec_evidence import questions
from app.services.research_jobs.sec_evidence import retrieval as sec_retrieval
from app.services.research_jobs.sec_evidence import retrieval_configuration
from database.documents import evaluation_models
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
    GoldenRetrievalSet,
    RetrievalScenario,
)
from evaluation.sec_retrieval.scoring import (
    MATCHING_POLICY_ID,
    MATCHING_POLICY_VERSION,
    MacroMetrics,
    QuestionMetrics,
)

EVALUATOR_VERSION = "v1"
ERROR_LIMIT = 2000
QUESTION_FAILURES_DETAIL = "One or more questions failed; inspect question results"


class RunStatus(StrEnum):
    """Lifecycle status saved on runs and question results."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class CompletedQuestion:
    """A scored question; `selected` is None for scenario runs."""

    question_id: str
    ranking: sec_retrieval.QuestionRanking
    metrics: tuple[QuestionMetrics, ...]
    selected: tuple[sec_retrieval.PooledChunk, ...] | None


@dataclass(frozen=True, slots=True)
class FailedQuestion:
    """A failed question, with its ranking if retrieval finished."""

    question_id: str
    ranking: sec_retrieval.QuestionRanking | None
    error: Exception


@dataclass(frozen=True, slots=True)
class CompletedRun:
    """A completed run's saved baseline and aggregate scores."""

    run_id: UUID
    document_set_digest: str
    question_set_digest: str
    golden_set_digest: str
    scenario_id: str
    scenario_version: str
    scenario_digest: str
    evaluator_version: str
    matching_policy_id: str
    matching_policy_version: str
    policy_identities: dict[str, Any]
    aggregate_metrics: list[dict[str, Any]]


def to_json(value: object) -> Any:
    """Convert nested evaluation values to portable JSON without losing fractions."""

    def default(item: object) -> object:
        if isinstance(item, Fraction):
            return encode_fraction(item)
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json")
        if is_dataclass(item) and not isinstance(item, type):
            return asdict(item)
        raise TypeError(f"Cannot serialize {type(item).__name__}")

    return json.loads(json.dumps(value, default=default))


def encode_fraction(value: Fraction) -> dict[str, int | float]:
    return {
        "numerator": value.numerator,
        "denominator": value.denominator,
        "decimal": float(value),
    }


def decode_fraction(value: dict[str, Any]) -> Fraction:
    return Fraction(value["numerator"], value["denominator"])


def error_detail(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"[:ERROR_LIMIT]


def inputs_snapshot(
    *,
    documents: EvaluationDocumentSet,
    scenario: RetrievalScenario,
    golden: GoldenRetrievalSet,
    question_set: questions.QuestionSet,
    k_values: tuple[int, ...],
    configuration: retrieval_configuration.SecRetrievalConfiguration | None,
) -> dict[str, Any]:
    """Lay out the inputs saved on a run; configuration runs add two keys."""
    snapshot = {
        "document_set": to_json(documents),
        "scenario": to_json(scenario),
        "golden_set": to_json(golden),
        "question_set": to_json(question_set),
        "k_values": list(k_values),
    }
    if configuration is not None:
        snapshot["configuration"] = to_json(configuration)
        snapshot["execution_digest"] = configuration.execution_digest
    return snapshot


async def claim_or_reuse(
    session: AsyncSession,
    *,
    identity_digest: str,
    inputs: dict[str, Any],
    policy_identities: dict[str, Any],
) -> evaluation_models.SecRetrievalEvaluationRun:
    """Return the terminal run saved under this identity, or claim a RUNNING one.

    Raises:
        ValueError: If a run with this identity is still running.
    """
    existing = (
        await session.execute(_run_by_identity(identity_digest))
    ).scalar_one_or_none()
    if existing is not None:
        return _require_terminal(existing)
    run = evaluation_models.SecRetrievalEvaluationRun(
        identity_digest=identity_digest,
        status=RunStatus.RUNNING,
        evaluator_version=EVALUATOR_VERSION,
        matching_policy_id=MATCHING_POLICY_ID,
        matching_policy_version=MATCHING_POLICY_VERSION,
        inputs=inputs,
        policy_identities=policy_identities,
    )
    try:
        async with session.begin_nested():
            session.add(run)
            await session.flush()
    except IntegrityError:
        # Another process claimed the identity first.
        await session.rollback()
    else:
        await session.commit()
        return run
    winner = (await session.execute(_run_by_identity(identity_digest))).scalar_one()
    return _require_terminal(winner)


async def record_question(
    session: AsyncSession, run_id: UUID, outcome: CompletedQuestion | FailedQuestion
) -> None:
    """Commit one question's result; `selected` is saved under `rankings`."""
    if isinstance(outcome, FailedQuestion):
        result = evaluation_models.SecRetrievalQuestionResult(
            run_id=run_id,
            question_id=outcome.question_id,
            status=RunStatus.FAILED,
            rankings=None if outcome.ranking is None else to_json(outcome.ranking),
            error_detail=error_detail(outcome.error),
        )
    else:
        rankings = to_json(outcome.ranking)
        if outcome.selected is not None:
            rankings["selected"] = to_json(outcome.selected)
        result = evaluation_models.SecRetrievalQuestionResult(
            run_id=run_id,
            question_id=outcome.question_id,
            status=RunStatus.COMPLETED,
            rankings=rankings,
            metrics=to_json(outcome.metrics),
        )
    session.add(result)
    await session.commit()


async def complete(
    session: AsyncSession,
    run: evaluation_models.SecRetrievalEvaluationRun,
    aggregate_metrics: Sequence[MacroMetrics],
) -> evaluation_models.SecRetrievalEvaluationRun:
    run.aggregate_metrics = to_json(aggregate_metrics)
    run.status = RunStatus.COMPLETED
    run.finished_at = datetime.now(timezone.utc)
    await session.commit()
    return run


async def fail_unfinished(
    session: AsyncSession,
    run_id: UUID,
    question_ids: Iterable[str],
    *,
    detail: str,
) -> evaluation_models.SecRetrievalEvaluationRun:
    """Roll back, then commit the run and every unsaved question as FAILED."""
    await session.rollback()
    run = await session.get(evaluation_models.SecRetrievalEvaluationRun, run_id)
    if run is None:
        raise RuntimeError("Evaluation run disappeared during execution")
    run.status = RunStatus.FAILED
    run.error_detail = detail
    saved = set(
        (
            await session.execute(
                select(evaluation_models.SecRetrievalQuestionResult.question_id).where(
                    evaluation_models.SecRetrievalQuestionResult.run_id == run_id
                )
            )
        ).scalars()
    )
    for question_id in question_ids:
        if question_id not in saved:
            session.add(
                evaluation_models.SecRetrievalQuestionResult(
                    run_id=run_id,
                    question_id=question_id,
                    status=RunStatus.FAILED,
                    error_detail=detail,
                )
            )
    run.finished_at = datetime.now(timezone.utc)
    await session.commit()
    return run


async def read_completed_run(session: AsyncSession, run_id: UUID) -> CompletedRun:
    """Raises ValueError unless the run is completed with aggregate scores."""
    run = await session.get(evaluation_models.SecRetrievalEvaluationRun, run_id)
    if run is None or run.status != RunStatus.COMPLETED or not run.aggregate_metrics:
        raise ValueError(f"Run {run_id} is not a completed evaluation")
    scenario = run.inputs["scenario"]
    return CompletedRun(
        run_id=run.id,
        document_set_digest=run.inputs["document_set"]["content_digest"],
        question_set_digest=run.inputs["question_set"]["content_digest"],
        golden_set_digest=run.inputs["golden_set"]["content_digest"],
        scenario_id=scenario["scenario_id"],
        scenario_version=scenario["version"],
        scenario_digest=scenario["content_digest"],
        evaluator_version=run.evaluator_version,
        matching_policy_id=run.matching_policy_id,
        matching_policy_version=run.matching_policy_version,
        policy_identities=run.policy_identities,
        aggregate_metrics=run.aggregate_metrics,
    )


def _run_by_identity(identity_digest: str):
    return select(evaluation_models.SecRetrievalEvaluationRun).where(
        evaluation_models.SecRetrievalEvaluationRun.identity_digest == identity_digest
    )


def _require_terminal(
    run: evaluation_models.SecRetrievalEvaluationRun,
) -> evaluation_models.SecRetrievalEvaluationRun:
    if run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
        return run
    raise RuntimeError("An evaluation with these pinned inputs is already running")
