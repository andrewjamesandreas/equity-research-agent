"""Inspect, check, compare and replay saved extraction runs without model calls.

`rerun` is the one command here that makes model calls, and it requires
``--live``.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from uuid import UUID

import click
import yaml

from database.base import Base
from database.session import get_db
from evaluation.common.output import write_evaluation_json, write_evaluation_yaml
from evaluation.sec_extraction.benchmark_bundle import fetch_prompt_bundle_command
from evaluation.sec_extraction.checkpoint_contract import (
    AssessmentEvaluationCheckpointError,
)
from evaluation.sec_extraction.comparison import compare_saved_runs
from evaluation.sec_extraction.evaluation_store import (
    AssessmentEvaluationRepository,
    SavedAssessmentEvaluation,
)
from evaluation.sec_extraction.integrity import check_saved_run
from evaluation.sec_extraction.numeric_coverage import numeric_coverage_command
from evaluation.sec_extraction.prompt_experiment import prompt_preflight_command
from evaluation.sec_extraction.replay import replay_run
from evaluation.sec_extraction.rerun import rerun_command

_FORMAT = click.option(
    "--format", "output_format", type=click.Choice(("yaml", "json")), default="yaml"
)


def saved_run_records(saved: SavedAssessmentEvaluation) -> dict:
    """Represent every committed row without reconstructing a report or defaults."""
    return {
        "run": _row_values(saved.run),
        "cases": [_row_values(case) for case in saved.cases],
        "attempts": [_row_values(attempt) for attempt in saved.attempts],
        "reviews": [_row_values(review) for review in saved.reviews],
        "summary": _row_values(saved.summary) if saved.summary else None,
    }


def _row_values(row: Base) -> dict:
    return {
        column.key: _json_value(getattr(row, column.key))
        for column in row.__table__.columns
    }


def _json_value(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


async def _load(run_id: UUID) -> SavedAssessmentEvaluation:
    async with asynccontextmanager(get_db)() as session:
        saved = await AssessmentEvaluationRepository(session).load(run_id)
    if saved is None:
        raise click.ClickException(f"Assessment evaluation run {run_id} was not found")
    return saved


def _echo(payload: dict, output_format: str) -> None:
    if output_format == "json":
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        click.echo(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))


@click.group()
def main() -> None:
    """Inspect stored evaluations or explicitly start a new linked experiment."""


@main.command()
@click.argument("run_id", type=click.UUID)
@_FORMAT
def inspect(run_id: UUID, output_format: str) -> None:
    """Print every saved record for RUN_ID."""
    _echo(saved_run_records(asyncio.run(_load(run_id))), output_format)


@main.command()
@click.argument("run_id", type=click.UUID)
@click.option(
    "--output", type=click.Path(path_type=Path, dir_okay=False), required=True
)
@_FORMAT
def export(run_id: UUID, output: Path, output_format: str) -> None:
    """Write a readable YAML or JSON copy of the current database state."""
    payload = saved_run_records(asyncio.run(_load(run_id)))
    if output_format == "json":
        write_evaluation_json(output, payload)
    else:
        write_evaluation_yaml(output, payload)
    click.echo(f"Exported {run_id} to {output}")


@main.command()
@click.argument("run_id", type=click.UUID)
@click.option(
    "--require",
    type=click.Choice(("integrity", "replay", "resume")),
    default="integrity",
)
def check(run_id: UUID, require: str) -> None:
    """Check saved identities and any requested operation prerequisites."""
    result = check_saved_run(asyncio.run(_load(run_id)))
    click.echo(json.dumps(result, indent=2))
    if not result["valid"] or (
        require != "integrity" and not result[f"{require}_ready"]
    ):
        raise SystemExit(1)


@main.command("compare")
@click.argument("first_run_id", type=click.UUID)
@click.argument("second_run_id", type=click.UUID)
@click.option(
    "--non-paired", is_flag=True, help="Show separate summaries for unlike inputs."
)
@click.option(
    "--prompt-only",
    is_flag=True,
    help="Verify and score the signed-change prompt experiment.",
)
@_FORMAT
def compare(
    first_run_id: UUID,
    second_run_id: UUID,
    non_paired: bool,
    prompt_only: bool,
    output_format: str,
) -> None:
    """Compare all selected cases and saved metrics for two database runs."""

    async def load_runs() -> tuple[
        SavedAssessmentEvaluation, SavedAssessmentEvaluation
    ]:
        return await _load(first_run_id), await _load(second_run_id)

    if non_paired and prompt_only:
        raise click.UsageError("--prompt-only requires a paired comparison")
    mode = "prompt_only" if prompt_only else "non_paired" if non_paired else "paired"
    try:
        first, second = asyncio.run(load_runs())
        result = compare_saved_runs(first, second, mode=mode)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    _echo(result, output_format)


@main.command("replay")
@click.argument("run_id", type=click.UUID)
def replay(run_id: UUID) -> None:
    """Resolve saved responses into a separate immutable run without model calls."""
    try:
        replay_id = asyncio.run(replay_run(run_id, asynccontextmanager(get_db)))
    except (ValueError, AssessmentEvaluationCheckpointError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(str(replay_id))


main.add_command(rerun_command)
main.add_command(numeric_coverage_command)
main.add_command(fetch_prompt_bundle_command)
main.add_command(prompt_preflight_command)


if __name__ == "__main__":
    main()
