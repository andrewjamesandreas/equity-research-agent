"""Evaluate the memo writer on a saved memo run, and record what follows it.

`run` preflights an owned saved run, or with `--live` sends its writer request
once. `review`, `gateway` and `recover` attach records to a live trial's
attempt without a model call.
"""

import asyncio
import json
from pathlib import Path
from uuid import UUID

import click

from app.external_apis.adapters.object_storage import object_storage_from_settings
from database.session import async_session_factory
from evaluation.research_memo import evaluate
from evaluation.research_memo.evaluation_store import EvaluationStore
from evaluation.research_memo.inputs import EvaluationTarget
from evaluation.research_memo.records import GatewayRecord, ReviewRecord

_ATTEMPT_ID = click.option("--attempt-id", type=click.UUID, required=True)
_FILE = click.option(
    "--file", type=click.Path(path_type=Path, dir_okay=False), required=True
)


async def record_review(
    store: EvaluationStore,
    attempt_id: UUID,
    review_id: UUID,
    draft_digest: str,
    review_file: Path,
    ledger: Path | None = None,
) -> None:
    """Append a review of the attempt's retained draft, with an optional ledger.

    Raises:
        ValueError: The review names its own ledger as well, or the store
            rejects it.
    """
    payload = json.loads(review_file.read_text())
    if ledger is not None:
        refs = payload.setdefault("artifacts", {})
        if "ledger" in refs:
            raise ValueError("Supply the ledger as a file or an existing reference")
        refs["ledger"] = await store.attach_ledger(attempt_id, ledger.read_bytes())
    await store.review(
        review_id, attempt_id, draft_digest, ReviewRecord.model_validate(payload)
    )


async def record_gateway(
    store: EvaluationStore, attempt_id: UUID, spend_log_file: Path
) -> None:
    """Attach a gateway spend-log record to the attempt."""
    record = GatewayRecord.model_validate(json.loads(spend_log_file.read_text()))
    await store.reconcile(attempt_id, record)


def _store() -> EvaluationStore:
    """Use the application database and its private object storage."""
    return EvaluationStore(async_session_factory, object_storage_from_settings())


@click.group(help=__doc__)
def main() -> None:
    """Group the memo evaluation commands."""


@main.command()
@click.option("--job-id", type=click.UUID, required=True)
@click.option("--user-id", type=click.UUID, required=True)
@click.option("--run-id", type=click.UUID, required=True)
@click.option(
    "--output",
    type=click.Path(path_type=Path, dir_okay=False),
    required=True,
    help="New JSON report",
)
@click.option("--live", is_flag=True, help="Dispatch after preflight")
@click.option("--baseline-id", type=click.UUID)
@click.option("--retry-of", type=click.UUID)
@click.pass_context
def run(
    ctx: click.Context,
    job_id: UUID,
    user_id: UUID,
    run_id: UUID,
    output: Path,
    live: bool,
    baseline_id: UUID | None,
    retry_of: UUID | None,
) -> None:
    """Check saved inputs, or explicitly dispatch one live writer request.

    Exits 0 when the preflight passed or the live draft was accepted, 1 when
    the evaluation failed, and 2 when the report path is already in use.
    """
    target = EvaluationTarget(job_id, user_id, run_id)
    try:
        if live:
            report = asyncio.run(
                evaluate.run_live_trial(
                    target,
                    output,
                    sessions=async_session_factory,
                    store=_store(),
                    baseline_id=baseline_id,
                    retry_of=retry_of,
                )
            )
        else:
            report = asyncio.run(
                evaluate.run_preflight(target, output, sessions=async_session_factory)
            )
    except FileExistsError:
        click.echo(
            f"Report already exists: {output}. Inspect it before retrying.", err=True
        )
        ctx.exit(2)
    if report.attempt_id:
        click.echo(f"Evaluation attempt: {report.attempt_id}")
    click.echo(f"Memo evaluation report: {output}")
    ctx.exit(0 if report.status in ("preflight_passed", "accepted") else 1)


@main.command()
@_ATTEMPT_ID
@click.option("--review-id", type=click.UUID, required=True)
@click.option("--draft-digest", required=True)
@_FILE
@click.option(
    "--ledger",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Private grading ledger to retain with the review",
)
def review(
    attempt_id: UUID,
    review_id: UUID,
    draft_digest: str,
    file: Path,
    ledger: Path | None,
) -> None:
    """Append a review record of the attempt's retained draft."""
    asyncio.run(
        record_review(_store(), attempt_id, review_id, draft_digest, file, ledger)
    )


@main.command()
@_ATTEMPT_ID
@_FILE
def gateway(attempt_id: UUID, file: Path) -> None:
    """Attach a gateway spend-log record to the attempt."""
    asyncio.run(record_gateway(_store(), attempt_id, file))


@main.command()
@_ATTEMPT_ID
@click.option("--user-id", type=click.UUID, required=True)
@_FILE
def recover(attempt_id: UUID, user_id: UUID, file: Path) -> None:
    """Record a live trial's terminal local report that was not finished."""
    asyncio.run(
        evaluate.recover_live_trial(
            attempt_id,
            user_id,
            file,
            sessions=async_session_factory,
            store=_store(),
        )
    )


if __name__ == "__main__":
    main()
