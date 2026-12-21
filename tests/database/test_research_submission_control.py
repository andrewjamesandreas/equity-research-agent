"""Release pauses order after in-flight admissions and drain through the operator CLI."""

import asyncio
from uuid import uuid4

import pytest
from click.testing import CliRunner
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.cli import main as cli_main
from app.services.research_jobs.reports import list_research_jobs
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobFailureCause,
    Status,
)
from database.crud.research_jobs.submission_control import (
    ResearchSubmissionControlRepository,
    ResearchSubmissionsPaused,
)
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
)


@pytest.fixture
async def committed_sessions(get_session):
    """Return a factory of independent sessions on the committed test schema."""
    schema = await get_session.scalar(text("SELECT current_schema()"))
    engine = create_async_engine(
        get_session.bind.engine.url,
        poolclass=NullPool,
        connect_args={"options": f"-csearch_path={schema},public"},
    )
    try:
        yield async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_pause_waits_for_in_flight_admission_then_refuses_new_ones(
    committed_sessions,
):
    async with committed_sessions() as setup:
        await ResearchSubmissionControlRepository(setup).set_paused(
            False, reason=None, operator="setup"
        )
        await setup.commit()

    async with committed_sessions() as admission, committed_sessions() as operator:
        await ResearchSubmissionControlRepository(admission).require_open()

        async def pause() -> None:
            await ResearchSubmissionControlRepository(operator).set_paused(
                True, reason="Release v1.2.3", operator="release.sh"
            )
            await operator.commit()

        pausing = asyncio.create_task(pause())
        done, _ = await asyncio.wait({pausing}, timeout=0.5)
        assert not done, "pause committed while an admission held the switch"

        await admission.commit()
        await asyncio.wait_for(pausing, timeout=5)

    async with committed_sessions() as later:
        with pytest.raises(ResearchSubmissionsPaused):
            await ResearchSubmissionControlRepository(later).require_open()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_operator_cli_pauses_reports_waits_for_active_jobs_and_fails_a_stuck_sec_job(
    get_session, committed_sessions, monkeypatch
):
    user = UserTable(
        username=f"drain-{uuid4().hex[:8]}",
        email=f"{uuid4()}@example.com",
        hashed_password="hash",
    )
    get_session.add(user)
    await get_session.flush()
    job = ResearchJob(user_id=user.id, ticker="AAPL", status=Status.RUNNING)
    sec_job = SecFilingProcessingJob(
        ticker="MSFT",
        user_id=user.id,
        filing_selection_policy={"forms": ["10-K"]},
        chunking_policy={"policy_id": "document", "version": "1"},
        embedding_policy={"policy_id": "embedding", "version": "1"},
        status=SecFilingProcessingJobStatus.RUNNING,
    )
    get_session.add_all([job, sec_job])
    await get_session.flush()
    owned_sec_job = SecFilingProcessingJob(
        ticker="AAPL",
        user_id=user.id,
        research_job_id=job.id,
        filing_selection_policy={"forms": ["10-K"]},
        chunking_policy={"policy_id": "document", "version": "1"},
        embedding_policy={"policy_id": "embedding", "version": "1"},
        status=SecFilingProcessingJobStatus.RUNNING,
    )
    get_session.add(owned_sec_job)
    await get_session.flush()
    job.sec_filing_processing_job_id = owned_sec_job.id
    await get_session.commit()
    monkeypatch.setattr(cli_main, "async_session_factory", committed_sessions)

    def run(*args: str):
        return CliRunner().invoke(cli_main.cli, list(args))

    paused = await asyncio.to_thread(
        run,
        "pause-research-submissions",
        "--reason",
        "Release v1.2.3",
        "--operator",
        "ops",
    )
    status = await asyncio.to_thread(run, "research-submission-status")
    timed_out = await asyncio.to_thread(run, "wait-for-idle-research", "--timeout", "0")

    assert paused.exit_code == 0, paused.output
    assert "paused by ops" in status.output and "Release v1.2.3" in status.output
    assert str(job.id) in status.output and str(sec_job.id) in status.output
    assert timed_out.exit_code != 0 and str(job.id) in timed_out.output

    owned = await asyncio.to_thread(
        run,
        "fail-sec-processing-job",
        "--job-id",
        str(owned_sec_job.id),
        "--verified-worker-failure",
    )
    await get_session.refresh(job)
    await get_session.refresh(owned_sec_job)
    (listed,) = await list_research_jobs(get_session, user.id)
    sec_busy = await asyncio.to_thread(run, "wait-for-idle-research", "--timeout", "0")

    assert owned.exit_code == 0, owned.output
    assert job.status == Status.FAILED
    assert job.failure_cause == ResearchJobFailureCause.WORKER_STOPPED
    assert str(owned_sec_job.id) in job.failure_detail
    worker_stopped = (
        "The worker preparing SEC evidence stopped before it finished. "
        "Start a new research job."
    )
    assert owned_sec_job.status is SecFilingProcessingJobStatus.FAILED
    assert owned_sec_job.failure_detail == worker_stopped
    assert listed.message == worker_stopped
    assert sec_busy.exit_code != 0 and str(sec_job.id) in sec_busy.output
    assert str(job.id) not in sec_busy.output

    unverified = await asyncio.to_thread(
        run, "fail-sec-processing-job", "--job-id", str(sec_job.id)
    )
    failed = await asyncio.to_thread(
        run,
        "fail-sec-processing-job",
        "--job-id",
        str(sec_job.id),
        "--verified-worker-failure",
    )
    already_failed = await asyncio.to_thread(
        run,
        "fail-sec-processing-job",
        "--job-id",
        str(owned_sec_job.id),
        "--verified-worker-failure",
    )
    await get_session.refresh(sec_job)
    idle = await asyncio.to_thread(run, "wait-for-idle-research", "--timeout", "5")
    resumed = await asyncio.to_thread(
        run, "resume-research-submissions", "--operator", "ops"
    )
    reopened = await asyncio.to_thread(run, "research-submission-status")

    assert unverified.exit_code != 0
    assert failed.exit_code == 0, failed.output
    assert sec_job.status is SecFilingProcessingJobStatus.FAILED
    assert (
        already_failed.exit_code != 0 and "must be a running" in already_failed.output
    )
    assert idle.exit_code == 0, idle.output
    assert resumed.exit_code == 0, resumed.output
    assert "Submissions: open" in reopened.output
