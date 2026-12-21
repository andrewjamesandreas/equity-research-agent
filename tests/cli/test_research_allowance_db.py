"""Trusted allowance CLI persists auditable adjustments through independent sessions."""

import asyncio

import pytest
from click.testing import CliRunner
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.cli import main as cli_main
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchAllowanceEvent,
    UserRunQuota,
)
from database.crud.research_jobs.allowances import ResearchAllowanceRepository


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_operator_cli_adjusts_allowance_without_erasing_consumption(
    get_session, monkeypatch
):
    user = UserTable(
        username="operator-cli-user",
        email="operator-cli@example.com",
        hashed_password="hash",
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=2, runs_consumed=2))
    await get_session.commit()
    schema = await get_session.scalar(text("SELECT current_schema()"))
    # CliRunner invokes asyncio.run in its own thread; fresh connections prevent
    # an already-open asynchronous connection crossing event loops.
    engine = create_async_engine(
        get_session.bind.engine.url,
        poolclass=NullPool,
        connect_args={"options": f"-csearch_path={schema},public"},
    )
    monkeypatch.setattr(
        cli_main,
        "async_session_factory",
        async_sessionmaker(engine, expire_on_commit=False),
    )
    try:
        result = await asyncio.to_thread(
            CliRunner().invoke,
            cli_main.cli,
            [
                "adjust-research-allowance",
                "--username",
                user.username,
                "--delta",
                "1",
                "--reason",
                "Restore a failed pilot attempt",
                "--operator",
                "operator@example.com",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Granted: 3; consumed: 2; remaining: 1" in result.output
        allowance = await ResearchAllowanceRepository(get_session).get(user.id)
        assert allowance.remaining == 1 and allowance.runs_consumed == 2
        event = await get_session.scalar(select(ResearchAllowanceEvent))
        assert (
            event.reason == "Restore a failed pilot attempt"
            and event.operator == "operator@example.com"
        )
        assert event.delta == 1 and event.research_job_id is None
        rejected = await asyncio.to_thread(
            CliRunner().invoke,
            cli_main.cli,
            [
                "adjust-research-allowance",
                "--username",
                user.username,
                "--delta",
                "0",
                "--reason",
                "No change",
                "--operator",
                "operator@example.com",
            ],
        )
        assert rejected.exit_code != 0
        assert (
            await ResearchAllowanceRepository(get_session).get(user.id)
        ).remaining == 1
    finally:
        await engine.dispose()
