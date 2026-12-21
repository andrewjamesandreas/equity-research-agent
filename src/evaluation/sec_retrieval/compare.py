"""Compare completed retrieval runs against their pinned evaluation baseline."""

import asyncio
import json
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

import click
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import async_session_factory
from evaluation.sec_retrieval import runs

SCORE_FIELDS = (
    "evidence_requirement_recall",
    "required_evidence_recall",
    "question_success",
    "first_recovery_reciprocal_rank",
)


@dataclass(frozen=True)
class ComparedRun:
    run_id: UUID
    scenario_id: str
    scenario_version: str
    scenario_digest: str
    policies: dict[str, Any]
    scores: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class RunComparison:
    first: ComparedRun
    second: ComparedRun
    differing_baseline_fields: tuple[str, ...]
    score_deltas: tuple[dict[str, Any], ...] | None


def _baseline(run: runs.CompletedRun) -> dict[str, Any]:
    return {
        "document_set_digest": run.document_set_digest,
        "question_set_digest": run.question_set_digest,
        "golden_set_digest": run.golden_set_digest,
        "matching_policy_id": run.matching_policy_id,
        "matching_policy_version": run.matching_policy_version,
        "evaluator_version": run.evaluator_version,
        "k_values": tuple(sorted(score["k"] for score in _scores(run))),
    }


def _scores(run: runs.CompletedRun) -> list[dict[str, Any]]:
    return [
        {
            **score,
            **{
                field: runs.encode_fraction(runs.decode_fraction(score[field]))
                for field in SCORE_FIELDS
            },
        }
        for score in run.aggregate_metrics
    ]


def _delta(second: dict[str, Any], first: dict[str, Any]) -> dict[str, int | float]:
    return runs.encode_fraction(
        runs.decode_fraction(second) - runs.decode_fraction(first)
    )


def _describe(run: runs.CompletedRun) -> ComparedRun:
    return ComparedRun(
        run_id=run.run_id,
        scenario_id=run.scenario_id,
        scenario_version=run.scenario_version,
        scenario_digest=run.scenario_digest,
        policies=run.policy_identities,
        scores=tuple(_scores(run)),
    )


async def compare_runs(
    session: AsyncSession, first_run_id: UUID, second_run_id: UUID
) -> RunComparison:
    """Read two completed runs and calculate second-minus-first score deltas if compatible.

    Raises:
        ValueError: If either run is absent or has no completed aggregate scores.
    """
    first_run = await runs.read_completed_run(session, first_run_id)
    second_run = await runs.read_completed_run(session, second_run_id)
    first_baseline = _baseline(first_run)
    second_baseline = _baseline(second_run)
    differences = tuple(
        field
        for field in first_baseline
        if first_baseline[field] != second_baseline[field]
    )

    deltas = None
    if not (set(differences) - {"k_values"}):
        second_by_k = {score["k"]: score for score in _scores(second_run)}
        shared_scores = sorted(
            (score for score in _scores(first_run) if score["k"] in second_by_k),
            key=lambda score: score["k"],
        )
        deltas = (
            tuple(
                {
                    "k": first["k"],
                    **{
                        field: _delta(second_by_k[first["k"]][field], first[field])
                        for field in SCORE_FIELDS
                    },
                }
                for first in shared_scores
            )
            or None
        )
    return RunComparison(
        _describe(first_run), _describe(second_run), differences, deltas
    )


@click.command()
@click.argument("first_run_id", type=click.UUID)
@click.argument("second_run_id", type=click.UUID)
def cli(first_run_id: UUID, second_run_id: UUID) -> None:
    """Compare two completed SEC retrieval evaluation runs by UUID."""

    async def execute() -> RunComparison:
        async with async_session_factory() as session:
            return await compare_runs(session, first_run_id, second_run_id)

    try:
        result = asyncio.run(execute())
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(asdict(result), default=str, indent=2))


if __name__ == "__main__":
    cli()
