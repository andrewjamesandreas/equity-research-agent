"""Evaluate the memo writer on an owned saved run, and recover an unfinished live trial.

Every evaluation reserves its local JSON report before any model I/O. A live
trial writes that report before it records the result in the store, so
`recover_live_trial` can finish the record from the report alone.
"""

from collections.abc import Awaitable, Callable
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.research_memo import request
from evaluation.common import provenance
from evaluation.common.output import write_evaluation_json
from evaluation.research_memo.evaluation_store import EvaluationStore
from evaluation.research_memo.experimental_runner import evaluate_memo
from evaluation.research_memo.inputs import EvaluationTarget, load_evaluation_inputs
from evaluation.research_memo.report import Failure, MemoEvaluationReport, Preflight

# A failed read of the saved inputs is reported, not raised.
_READ_ERRORS = (SQLAlchemyError, ValueError, PermissionError)


async def run_preflight(
    target: EvaluationTarget,
    output: Path,
    *,
    sessions: async_sessionmaker[AsyncSession],
) -> MemoEvaluationReport:
    """Render and measure the saved run's writer request without contacting the gateway.

    Args:
        target: The owned memo run to evaluate.
        output: Fresh path for the private JSON report.
        sessions: Factory for the read of the saved inputs.

    Returns:
        The saved report, `preflight_passed` or `failed`.

    Raises:
        FileExistsError: A report already exists at `output`.
    """
    _reserve_report(
        output,
        MemoEvaluationReport(
            status="started", run_id=target.run_id, live=False, attempt_id=None
        ),
    )
    try:
        saved, sec = await load_evaluation_inputs(target, sessions)
    except _READ_ERRORS as error:
        report = _read_failure(error)
    else:
        report = await evaluate_memo(saved, sec)
    _write_report(output, report, target, live=False)
    return report


async def run_live_trial(
    target: EvaluationTarget,
    output: Path,
    *,
    sessions: async_sessionmaker[AsyncSession],
    store: EvaluationStore,
    baseline_id: UUID | None = None,
    retry_of: UUID | None = None,
) -> MemoEvaluationReport:
    """Repeat preflight, send the writer request once, and record the attempt.

    A surviving `started` report signals an interrupted invocation.

    Args:
        target: The owned memo run to evaluate.
        output: Fresh path for the private JSON report.
        sessions: Factory for the read of the saved inputs.
        store: Durable record of the attempt and its artifacts.
        baseline_id: Optional comparison attempt on the same source.
        retry_of: Optional preceding attempt on the same source.

    Returns:
        The saved report, `accepted` or `failed`.

    Raises:
        FileExistsError: A report already exists at `output`.
        ValueError: The new attempt ID was already reserved.
    """
    attempt_id = uuid4()
    _reserve_report(
        output,
        MemoEvaluationReport(
            status="started", run_id=target.run_id, live=True, attempt_id=attempt_id
        ),
    )
    try:
        saved, sec = await load_evaluation_inputs(target, sessions)
    except _READ_ERRORS as error:
        report = _read_failure(error)
        _write_report(output, report, target, live=True)
        return report
    if not await store.reserve(
        attempt_id,
        target.run_id,
        started_at=datetime.now(UTC),
        revision=provenance.git_revision(),
        baseline=baseline_id,
        retry_of=retry_of,
    ):
        raise ValueError("Attempt ID already reserved")
    report = await evaluate_memo(
        saved,
        sec,
        live=True,
        checkpoint=_store_checkpoint(store, attempt_id, target.run_id, sec),
        gateway_call_id=attempt_id,
    )
    report.attempt_id = attempt_id
    # Write the local report first: recover_live_trial finishes from it.
    _write_report(output, report, target, live=True)
    await store.finish(
        attempt_id, target.run_id, report, sec, saved, finished_at=datetime.now(UTC)
    )
    return report


async def recover_live_trial(
    attempt_id: UUID,
    user_id: UUID,
    report_path: Path,
    *,
    sessions: async_sessionmaker[AsyncSession],
    store: EvaluationStore,
) -> None:
    """Record a live trial's terminal local report that the store did not finish.

    The finish time is the report file's modification time, when the live
    trial wrote its result. Replaying a recovered report changes nothing.

    Args:
        attempt_id: The reserved attempt the report belongs to.
        user_id: Owner of the report's memo run.
        report_path: The live trial's local JSON report.
        sessions: Factory for the read of the saved inputs.
        store: Durable record of the attempt and its artifacts.

    Raises:
        ValueError: The report lacks its memo run or research job, or differs
            from the recorded attempt.
    """
    report = MemoEvaluationReport.model_validate(json.loads(report_path.read_text()))
    if report.run_id is None or report.research_job_id is None:
        raise ValueError("Report lacks its memo run or research job")
    target = EvaluationTarget(report.research_job_id, user_id, report.run_id)
    saved, sec = await load_evaluation_inputs(target, sessions)
    finished_at = datetime.fromtimestamp(report_path.stat().st_mtime, UTC)
    await store.finish(
        attempt_id, target.run_id, report, sec, saved, finished_at=finished_at
    )


def _reserve_report(output: Path, started: MemoEvaluationReport) -> None:
    """Create the private report file with its `started` state, durably.

    Raises:
        FileExistsError: A report already exists at `output`.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(
        os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as stream:
        json.dump(started.as_json(), stream)
        stream.flush()
        os.fsync(stream.fileno())


def _read_failure(error: Exception) -> MemoEvaluationReport:
    """Report a failed read of the saved inputs without leaking database detail."""
    detail = (
        "Database read failed"
        if isinstance(error, SQLAlchemyError)
        else str(error)[:2000]
    )
    return MemoEvaluationReport(
        status="failed",
        failure=Failure(type=type(error).__name__, message=detail),
        known_usage={"requests": 0},
    )


def _store_checkpoint(
    store: EvaluationStore,
    attempt_id: UUID,
    run_id: UUID,
    sec: request.SecProjection,
) -> Callable[[bytes, Preflight], Awaitable[None]]:
    """Return the callback that retains the exact request before it is sent."""

    async def checkpoint(wire: bytes, preflight: Preflight) -> None:
        """Verify durable evidence and request identity before sending."""
        await store.checkpoint(attempt_id, run_id, wire, preflight, sec)

    return checkpoint


def _write_report(
    output: Path,
    report: MemoEvaluationReport,
    target: EvaluationTarget,
    *,
    live: bool,
) -> None:
    """Label the report with its memo run and replace the reserved local file."""
    report.run_id = target.run_id
    report.research_job_id = target.research_job_id
    report.live = live
    write_evaluation_json(output, report.as_json())
