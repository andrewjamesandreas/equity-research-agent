"""Trusted account resets revoke credentials without replacing owned research."""

import asyncio

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.endpoints.research_jobs import router as api_router
from app.api.auth import router as auth_router
from app.cli import main as cli_main
from app.services import accounts
from app.services.accounts import (
    CredentialsRevokedError,
    change_password,
    hash_password,
    reset_account_password,
    verify_password,
)
from database.accounts.models import UserTable
from database.research_jobs.models import ResearchJob, UserRunQuota
from database.crud.accounts import BrowserSessionRepository
from database.session import get_db

pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)


@pytest.fixture
async def reset_sessions(get_session, monkeypatch):
    schema = await get_session.scalar(text("SELECT current_schema()"))
    # The operator command runs asyncio.run in a worker thread. NullPool keeps
    # database connections local to the loop which acquires them.
    engine = create_async_engine(
        get_session.bind.engine.url,
        poolclass=NullPool,
        connect_args={"options": f"-csearch_path={schema},public"},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(cli_main, "async_session_factory", factory)
    try:
        yield factory
    finally:
        await engine.dispose()


async def run_reset(username):
    return await asyncio.to_thread(
        CliRunner().invoke,
        cli_main.cli,
        ["reset-user-password", "--username", username],
    )


@pytest.fixture
async def reset_account(reset_sessions):
    old_password = "existing-account-password"
    async with reset_sessions() as session:
        user = UserTable(
            username="reset-account",
            email="reset@example.com",
            hashed_password=hash_password(old_password),
            must_change_password=False,
        )
        session.add(user)
        await session.flush()
        session.add(UserRunQuota(user_id=user.id, run_limit=7, runs_consumed=3))
        session.add(ResearchJob(user_id=user.id, ticker="AAPL", status="completed"))
        cookie = await BrowserSessionRepository(session).create(user)
        await session.commit()
        return user.id, old_password, cookie, user.hashed_password


async def test_operator_reset_revokes_old_credentials_and_preserves_owned_research(
    reset_sessions,
    reset_account,
    caplog,
):
    user_id, old_password, _, _ = reset_account
    username, email = "reset-account", "reset@example.com"

    async def database():
        async with reset_sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(api_router)
    app.dependency_overrides[get_db] = database
    origin = {"Origin": "https://reset.test"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://reset.test"
    ) as old_browser:
        token = (
            await old_browser.post(
                "/auth/token", data={"username": username, "password": old_password}
            )
        ).json()["access_token"]
        old_bearer = {"Authorization": f"Bearer {token}"}
        assert (
            await old_browser.post(
                "/auth/session",
                headers=origin,
                data={"username": username, "password": old_password},
            )
        ).status_code == 200
        before_history = (await old_browser.get("/research-jobs")).json()
        before_allowance = (await old_browser.get("/research-allowance")).json()
        assert [job["ticker"] for job in before_history] == ["AAPL"]
        assert before_allowance["runs_consumed"] == 3

        result = await run_reset(username)
        assert result.exit_code == 0, result.output
        assert result.output.count("Temporary password:") == 1
        temporary_password = result.output.split("Temporary password: ", 1)[
            1
        ].splitlines()[0]
        assert old_password not in result.output and token not in result.output
        assert "argon2" not in result.output
        assert temporary_password not in caplog.text
        assert (await old_browser.get("/auth/session")).status_code == 401
        assert (
            await old_browser.get("/research-jobs", headers=old_bearer)
        ).status_code == 401
        assert (
            await old_browser.post(
                "/auth/token", data={"username": username, "password": old_password}
            )
        ).status_code == 401

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://reset.test"
        ) as fresh_browser:
            login = await fresh_browser.post(
                "/auth/session",
                headers=origin,
                data={"username": username, "password": temporary_password},
            )
            assert login.status_code == 200
            assert login.json() == {
                "id": str(user_id),
                "username": username,
                "email": email,
                "must_change_password": True,
            }
            assert (await fresh_browser.get("/research-jobs")).status_code == 403
            changed = await fresh_browser.post(
                "/trial/change_password",
                headers=origin,
                json={
                    "old_password": temporary_password,
                    "new_password": "new-account-password",
                    "retyped_new_password": "new-account-password",
                },
            )
            assert changed.status_code == 204
            assert (await fresh_browser.get("/research-jobs")).json() == before_history
            assert (
                await fresh_browser.get("/research-allowance")
            ).json() == before_allowance
            assert (
                await fresh_browser.get("/research-jobs", headers=old_bearer)
            ).status_code == 401
        assert (await old_browser.get("/auth/session")).status_code == 401


async def test_unknown_account_returns_no_credentials_and_preserves_existing_account(
    reset_sessions,
    reset_account,
    caplog,
):
    user_id, old_password, cookie, stored_hash = reset_account
    result = await run_reset("unknown-account")
    assert result.exit_code == 1
    assert "Account does not exist" in result.output
    assert "Temporary password:" not in result.output
    async with reset_sessions() as session:
        user = await session.get(UserTable, user_id)
        assert user.hashed_password == stored_hash and verify_password(
            old_password, stored_hash
        )
        assert user.credential_version == 0 and user.must_change_password is False
        assert await BrowserSessionRepository(session).get_user(cookie) is not None
    assert old_password not in caplog.text and stored_hash not in caplog.text


async def test_reset_transaction_failure_preserves_password_session_research_and_quota(
    reset_sessions,
    reset_account,
    monkeypatch,
    caplog,
):
    user_id, old_password, cookie, stored_hash = reset_account
    temporary_password = "a" * 64
    monkeypatch.setattr(accounts.secrets, "token_hex", lambda _: temporary_password)
    async with reset_sessions() as session, session.begin():
        await session.execute(
            text("""CREATE FUNCTION reject_reset_revocation() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'Reset revocation rejected' USING ERRCODE = '23514'; END;
            $$ LANGUAGE plpgsql""")
        )
        await session.execute(
            text("""CREATE TRIGGER reject_reset_revocation
            BEFORE DELETE ON browser_sessions FOR EACH ROW
            EXECUTE FUNCTION reject_reset_revocation()""")
        )
    result = await run_reset("reset-account")
    assert result.exit_code == 1
    assert "Password reset failed" in result.output
    assert "Temporary password:" not in result.output
    assert temporary_password not in result.output and "argon2" not in result.output
    assert temporary_password not in caplog.text and stored_hash not in caplog.text
    async with reset_sessions() as session:
        user = await session.get(UserTable, user_id)
        assert user.hashed_password == stored_hash and verify_password(
            old_password, stored_hash
        )
        assert user.credential_version == 0 and user.must_change_password is False
        assert await BrowserSessionRepository(session).get_user(cookie) is not None
        quota = await session.get(UserRunQuota, user_id)
        assert (quota.run_limit, quota.runs_consumed) == (7, 3)
        jobs = list(
            (
                await session.scalars(
                    select(ResearchJob).where(ResearchJob.user_id == user_id)
                )
            ).all()
        )
        assert len(jobs) == 1 and jobs[0].status == "completed"


async def test_pre_reset_password_change_cannot_undo_operator_reset(
    reset_sessions,
    reset_account,
):
    user_id, old_password, _, _ = reset_account
    async with reset_sessions() as stale_session:
        stale_user = await stale_session.get(UserTable, user_id)
        async with reset_sessions() as session:
            credentials = await reset_account_password(
                session, username="reset-account"
            )
        assert credentials.temporary_password not in repr(credentials)
        with pytest.raises(CredentialsRevokedError):
            await change_password(
                user=stale_user,
                current_password=old_password,
                new_password="stale-change-password",
                db=stale_session,
            )
        await stale_session.rollback()
    async with reset_sessions() as session:
        user = await session.get(UserTable, user_id)
        assert user.must_change_password is True
        assert verify_password(credentials.temporary_password, user.hashed_password)
