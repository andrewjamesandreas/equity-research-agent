"""Click helpers for local API runs."""

import asyncio
import click
import datetime
import uuid
import httpx
import json
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from alembic import command
from alembic.config import Config
from database.session import async_session_factory
from database.accounts.models import UserTable
from app.services.accounts import (
    AccountNotFoundError,
    TemporaryCredentials,
    hash_password,
    provision_trial_user,
    reset_account_password,
)
from database.crud.research_jobs.allowances import ResearchAllowanceRepository
from database.crud.research_jobs.lifecycle import ResearchJobLifecycle
from database.crud.research_jobs.submission_control import (
    ActiveResearchJob,
    ActiveSecProcessingJob,
    ResearchSubmissionControlRepository,
    SubmissionControlState,
)
from database.crud.research_memo.memo_interruptions import (
    InterruptionReason,
    MemoInterruptionRepository,
)

USER_ID_FILE = Path(".test_user_id")
ALEMBIC_CONFIG = Path("alembic.ini")


@click.group()
def cli():
    """Investment Agent Testing CLI"""
    pass


def _migrate_to_head() -> None:
    """Apply every Alembic migration, as deployments do before starting the API."""
    command.upgrade(Config(str(ALEMBIC_CONFIG)), "head")


async def _ensure_default_user():
    """Return the default user's ID, creating that user when it is missing."""
    async with async_session_factory() as session:
        stmt = select(UserTable).where(UserTable.username == "default_user")
        result = await session.execute(stmt)
        existing_user = result.scalars().first()

        if existing_user:
            return existing_user.id

        test_id = uuid.uuid4()
        user = UserTable(
            id=test_id,
            username="default_user",
            email="default_user@example.com",
            hashed_password=hash_password(uuid.uuid4().hex),
            must_change_password=False,
            is_trial=False,
        )
        session.add(user)
        await session.commit()
        return test_id


@cli.command(name="init-db")
def init_db_command():
    """Run `alembic upgrade head`, then create or retrieve a persistent test user.

    Run it from the repository root, where `alembic.ini` lives.
    """
    click.echo("🔍 Applying database migrations and checking for test user...")
    _migrate_to_head()
    user_id = asyncio.run(_ensure_default_user())

    USER_ID_FILE.write_text(str(user_id))

    click.echo(f"✅ Success! Test User ID: {user_id}")
    click.echo(
        f"📁 ID saved to {USER_ID_FILE}. Future commands will use this automatically."
    )


async def _provision_trial_user_logic():
    """Provision a trial user using the configured database schema."""
    async with async_session_factory() as session:
        return await provision_trial_user(session)


@cli.command(name="provision-trial-user")
def provision_trial_user_command():
    """Create a closed-beta trial user without exposing a public API route."""
    credentials = asyncio.run(_provision_trial_user_logic())
    click.echo("✅ Trial user provisioned")
    click.echo(f"Username: {credentials.username}")
    click.echo(f"Temporary password: {credentials.temporary_password}")
    click.echo("Deliver these credentials securely; the password is shown only once.")


async def _reset_user_password_logic(username: str) -> TemporaryCredentials:
    """Reset an existing account through trusted database access."""
    async with async_session_factory() as session:
        return await reset_account_password(session, username=username)


@cli.command(name="reset-user-password")
@click.option("--username", required=True, help="Existing account to reset.")
def reset_user_password_command(username: str) -> None:
    """Issue one-time temporary credentials and revoke previous credentials."""
    try:
        credentials = asyncio.run(_reset_user_password_logic(username))
    except AccountNotFoundError as error:
        raise click.ClickException(str(error)) from error
    except SQLAlchemyError as error:
        # Database exception text can include bound credential hashes. Keep the
        # operator-facing failure generic and never print uncommitted secrets.
        raise click.ClickException(
            "Password reset failed; no temporary credentials were issued. Check database access before retrying."
        ) from error
    click.echo("Account password reset")
    click.echo(f"Username: {credentials.username}")
    click.echo(f"Temporary password: {credentials.temporary_password}")
    click.echo(
        "Deliver these credentials securely; the user must change this password."
    )


async def _record_verified_memo_interruption(job_id: uuid.UUID) -> bool:
    """Preserve an operator-verified interruption against its original evidence selection."""
    async with async_session_factory() as session, session.begin():
        return await MemoInterruptionRepository(session).record(
            job_id, InterruptionReason.VERIFIED_WORKER_FAILURE
        )


@cli.command(name="record-memo-interruption")
@click.option("--job-id", type=click.UUID, required=True)
@click.option(
    "--verified-worker-failure",
    is_flag=True,
    help="Confirm logs show that this job's worker exited before memo selection.",
)
def record_memo_interruption_command(
    job_id: uuid.UUID, verified_worker_failure: bool
) -> None:
    """Expose recovery for an older run after reviewing its worker logs."""
    if not verified_worker_failure:
        raise click.UsageError("Verify the worker failure before recording it.")
    if not asyncio.run(_record_verified_memo_interruption(job_id)):
        raise click.ClickException(
            "The job must be running with an eligible saved evidence selection and no live writer."
        )
    click.echo(f"Memo recovery is available for {job_id}.")


async def _fail_abandoned_sec_processing_job(job_id: uuid.UUID) -> bool:
    async with async_session_factory() as session, session.begin():
        return await ResearchJobLifecycle(session).abandon_sec_processing_job(job_id)


@cli.command(name="fail-sec-processing-job")
@click.option("--job-id", type=click.UUID, required=True)
@click.option(
    "--verified-worker-failure",
    is_flag=True,
    help="Confirm logs show that this job's worker exited before it finished.",
)
def fail_sec_processing_job_command(
    job_id: uuid.UUID, verified_worker_failure: bool
) -> None:
    """Fail an abandoned SEC filing processing job and any ResearchJob it serves."""
    if not verified_worker_failure:
        raise click.UsageError("Verify the worker failure before failing the job.")
    if not asyncio.run(_fail_abandoned_sec_processing_job(job_id)):
        raise click.ClickException(
            "The job must be a running SEC filing processing job whose ResearchJob, "
            "if any, has not started its memo."
        )
    click.echo(
        f"SEC filing processing job {job_id} and any ResearchJob it serves are failed."
    )


@cli.command(name="analyze")
@click.option("--ticker", required=True, help="Stock ticker to analyze (e.g. AAPL)")
@click.option("--prompt", help="Optional custom instruction for the agents")
@click.option(
    "--submission-id",
    type=click.UUID,
    default=None,
    help="Reuse this UUID only to replay the same submission after response loss.",
)
@click.option(
    "--wait", is_flag=True, default=False, help="Wait for the analysis to complete"
)
@click.option("--url", default="http://localhost:8000", help="API Base URL")
@click.option(
    "--access-token",
    envvar="ACCESS_TOKEN",
    required=True,
    help="Bearer access token, or set ACCESS_TOKEN.",
)
def analyze_command(ticker, prompt, wait, url, access_token, submission_id):
    """Triggers a stock analysis via the FastAPI server."""

    click.echo(f"🚀 Triggering analysis for {ticker.upper()}...")

    payload = {"ticker": ticker}
    if prompt:
        payload["prompt"] = prompt

    submission_id = submission_id or uuid.uuid4()
    click.echo(f"Submission ID: {submission_id}")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Idempotency-Key": str(submission_id),
    }

    try:
        with httpx.Client(timeout=180.0) as client:
            response = client.post(
                f"{url}/analyze",
                data=payload,
                params={"wait": str(wait).lower()},
                headers=headers,
            )

        if response.status_code == 200:
            click.echo("✅ Analysis successful!")
            data = response.json()
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            report_path = Path(f"reports/{ticker.upper()}_{timestamp}.json")
            report_path.parent.mkdir(exist_ok=True)
            report_path.write_text(json.dumps(data, indent=2))
            click.echo(f"✅ Report saved to {report_path}")
            click.echo(json.dumps(data, indent=2))
        elif response.status_code == 202:
            click.echo("⏳ Analysis is running in background.")
            click.echo(response.json())
        else:
            click.echo(f"❌ API Error ({response.status_code}): {response.text}")

    except httpx.ConnectError:
        click.echo(
            f"❌ Error: Could not connect to API at {url}. Is the server running?"
        )
    except Exception as e:
        click.echo(f"❌ Unexpected Error: {e}")


async def _adjust_research_allowance_logic(
    username: str, delta: int, reason: str, operator: str
):
    async with async_session_factory() as session:
        user = await session.scalar(
            select(UserTable).where(UserTable.username == username)
        )
        if user is None:
            raise click.ClickException("Account does not exist")
        try:
            allowance = await ResearchAllowanceRepository(session).adjust(
                user.id, delta=delta, reason=reason, operator=operator
            )
            await session.commit()
        except ValueError as error:
            raise click.ClickException(str(error)) from error
        return allowance


@cli.command(name="adjust-research-allowance")
@click.option("--username", required=True)
@click.option("--delta", type=int, required=True)
@click.option("--reason", required=True)
@click.option("--operator", required=True)
def adjust_research_allowance_command(
    username: str, delta: int, reason: str, operator: str
):
    """Adjust an account's allowance through trusted database access."""
    allowance = asyncio.run(
        _adjust_research_allowance_logic(username, delta, reason, operator)
    )
    click.echo(
        f"Granted: {allowance.run_limit}; consumed: {allowance.runs_consumed}; remaining: {allowance.remaining}"
    )


async def _set_research_submissions_paused(
    paused: bool, reason: str | None, operator: str
) -> SubmissionControlState:
    async with async_session_factory() as session:
        try:
            state = await ResearchSubmissionControlRepository(session).set_paused(
                paused, reason=reason, operator=operator
            )
            await session.commit()
        except ValueError as error:
            raise click.ClickException(str(error)) from error
        return state


async def _research_submission_status() -> tuple[
    SubmissionControlState, list[ActiveResearchJob], list[ActiveSecProcessingJob]
]:
    async with async_session_factory() as session:
        repository = ResearchSubmissionControlRepository(session)
        return (
            await repository.state(),
            await repository.active_jobs(),
            await repository.active_sec_processing_jobs(),
        )


def _echo_active_jobs(
    jobs: list[ActiveResearchJob], sec_jobs: list[ActiveSecProcessingJob]
) -> None:
    click.echo(f"Active ResearchJobs: {len(jobs)}")
    for job in jobs:
        click.echo(
            f"  {job.id}  {job.ticker}  {job.status}  last updated {job.last_updated:%Y-%m-%d %H:%M:%S %Z}"
        )
    click.echo(f"Active SEC filing processing jobs: {len(sec_jobs)}")
    for sec_job in sec_jobs:
        click.echo(
            f"  {sec_job.id}  {sec_job.ticker}  {sec_job.status}  created {sec_job.created_at:%Y-%m-%d %H:%M:%S %Z}"
        )


@cli.command(name="pause-research-submissions")
@click.option("--reason", required=True)
@click.option("--operator", required=True)
def pause_research_submissions_command(reason: str, operator: str) -> None:
    """Reject new ResearchJobs and SEC filing processing jobs until resumed."""
    asyncio.run(_set_research_submissions_paused(True, reason, operator))
    click.echo("Research submissions paused.")


@cli.command(name="resume-research-submissions")
@click.option("--operator", required=True)
def resume_research_submissions_command(operator: str) -> None:
    """Accept new ResearchJobs and SEC filing processing jobs again."""
    asyncio.run(_set_research_submissions_paused(False, None, operator))
    click.echo("Research submissions resumed.")


@cli.command(name="research-submission-status")
def research_submission_status_command() -> None:
    """Show whether submissions are paused and which jobs are active."""
    state, jobs, sec_jobs = asyncio.run(_research_submission_status())
    if state.paused:
        click.echo(
            f"Submissions: paused by {state.changed_by} at {state.changed_at:%Y-%m-%d %H:%M:%S %Z} ({state.reason})"
        )
    else:
        click.echo("Submissions: open")
    _echo_active_jobs(jobs, sec_jobs)


async def _wait_for_idle_research(timeout: float, interval: float) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        _, jobs, sec_jobs = await _research_submission_status()
        if not jobs and not sec_jobs:
            return True
        if asyncio.get_running_loop().time() >= deadline:
            _echo_active_jobs(jobs, sec_jobs)
            return False
        click.echo(
            f"Waiting for {len(jobs)} active ResearchJob(s) and {len(sec_jobs)} SEC filing processing job(s)..."
        )
        await asyncio.sleep(interval)


@cli.command(name="wait-for-idle-research")
@click.option(
    "--timeout", type=click.FloatRange(min=0), default=1800, show_default=True
)
@click.option(
    "--interval", type=click.FloatRange(min=0.1), default=15, show_default=True
)
def wait_for_idle_research_command(timeout: float, interval: float) -> None:
    """Exit 0 once no ResearchJob or SEC filing processing job is active."""
    if not asyncio.run(_wait_for_idle_research(timeout, interval)):
        raise click.ClickException(f"Jobs were still active after {timeout:g} seconds")
    click.echo("No active ResearchJobs or SEC filing processing jobs.")


@cli.command(name="view-reports")
@click.option("--ticker", help="Filter by ticker")
@click.option("--last", is_flag=True, help="View only the most recent report")
def view_reports_command(ticker, last):
    """Lists and displays saved analysis reports."""
    reports_dir = Path("reports")
    if not reports_dir.exists():
        click.echo("📁 No reports directory found.")
        return

    pattern = f"{ticker.upper()}_*.json" if ticker else "*.json"
    reports = sorted(
        reports_dir.glob(pattern), key=lambda x: x.stat().st_mtime, reverse=True
    )

    if not reports:
        click.echo(f"📁 No reports found{' for ' + ticker.upper() if ticker else ''}.")
        return

    if last:
        report = reports[0]
        click.echo(f"📖 Reading most recent report: {report.name}")
        click.echo(report.read_text())
    else:
        click.echo("📂 Available Reports (Newest First):")
        for i, report in enumerate(reports, 1):
            click.echo(f"{i}. {report.name}")

        choice = click.prompt(
            "\nEnter report number to view (or 0 to exit)", type=int, default=0
        )
        if 0 < choice <= len(reports):
            click.echo(f"\n📖 Displaying {reports[choice - 1].name}:")
            click.echo(reports[choice - 1].read_text())


if __name__ == "__main__":
    cli()
