"""Verify artifact handling around an isolated memo evaluation invocation."""

import asyncio
import json
from pathlib import Path
from uuid import UUID

import pytest
from click.testing import CliRunner

from evaluation.research_memo import evaluate, run
from evaluation.research_memo.inputs import EvaluationTarget


def failing_sessions(error: BaseException, opened: list[None] | None = None):
    """Return a session factory that records each read in `opened` and raises `error`."""

    def open_session():
        if opened is not None:
            opened.append(None)
        raise error

    return open_session


async def test_failed_owned_read_records_zero_requests_in_private_report(
    tmp_path: Path,
) -> None:
    """Make an evidence read failure inspectable before any live dispatch."""
    path = tmp_path / "trial.json"
    example_id = UUID(int=1)
    target = EvaluationTarget(example_id, example_id, example_id)

    report = await evaluate.run_live_trial(
        target,
        path,
        sessions=failing_sessions(PermissionError("Foreign memo")),
        store=None,
    )

    assert report.status == "failed"
    saved = json.loads(path.read_text())
    assert saved["status"] == "failed"
    assert saved["known_usage"] == {"requests": 0}
    assert saved["failure"] == {"type": "PermissionError", "message": "Foreign memo"}
    assert path.stat().st_mode & 0o077 == 0


async def test_interruption_preserves_reservation_and_rejects_replay(
    tmp_path: Path,
) -> None:
    """Preserve an interrupted report and refuse to repeat its invocation."""
    path = tmp_path / "trial.json"
    example_id = UUID(int=2)
    target = EvaluationTarget(example_id, example_id, example_id)
    opened: list[None] = []
    sessions = failing_sessions(asyncio.CancelledError(), opened)

    with pytest.raises(asyncio.CancelledError):
        await evaluate.run_live_trial(target, path, sessions=sessions, store=None)
    with pytest.raises(FileExistsError):
        await evaluate.run_live_trial(target, path, sessions=sessions, store=None)

    assert len(opened) == 1
    assert json.loads(path.read_text())["status"] == "started"


def test_run_command_exits_2_and_keeps_an_existing_report(tmp_path: Path) -> None:
    """Refuse a used report path before reading any saved input."""
    path = tmp_path / "trial.json"
    path.write_text('{"status": "started"}')
    example_id = str(UUID(int=3))

    result = CliRunner().invoke(
        run.main,
        ["run", "--job-id", example_id, "--user-id", example_id]
        + ["--run-id", example_id, "--output", str(path)],
    )

    assert result.exit_code == 2
    assert "Report already exists" in result.output
    assert path.read_text() == '{"status": "started"}'
