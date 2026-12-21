"""Allowance acceptance, response-loss replay and concurrent operator adjustments."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.sec_evidence import retrieval_configuration
from app.services.research_jobs import submissions
from app.services.research_jobs.submissions import SubmissionIdentityConflict
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchAllowanceEvent,
    ResearchJob,
    ResearchJobWorkflowVersion,
    UserRunQuota,
)
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.research_jobs.allowances import (
    ResearchAllowanceExhausted,
    ResearchAllowanceRepository,
)
from database.documents.models import SecRetrievalConfiguration
from retrieval_configuration_test_fixtures import build_small_retrieval_configuration

pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)


@pytest.fixture(scope="module")
def allowance_configuration(sec_retrieval_configuration):
    return yaml.safe_dump(
        build_small_retrieval_configuration(sec_retrieval_configuration).model_dump(
            mode="json"
        )
    )


@pytest.fixture
async def allowance_account(
    get_session, monkeypatch, tmp_path, allowance_configuration
):
    path = tmp_path / "champion.yaml"
    path.write_text(allowance_configuration)
    monkeypatch.setattr(retrieval_configuration, "CHAMPION_CONFIGURATION_PATH", path)
    user = UserTable(
        is_trial=False,
        username="allowance-account",
        email="allowance@example.com",
        hashed_password="hash",
        must_change_password=False,
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=1))
    await get_session.commit()
    return (
        user.id,
        async_sessionmaker(get_session.bind.engine, expire_on_commit=False),
        path,
    )


async def submit(
    sessions,
    user_id,
    dispatch,
    *,
    submission_id=None,
    ticker="AAPL",
    **submission_options,
):
    async with sessions() as session:
        user = await session.get(UserTable, user_id)
        return await submissions.submit(
            dispatch,
            db=session,
            user=user,
            ticker=ticker,
            prompt=None,
            documents=None,
            storage=AsyncMock(),
            submission_id=submission_id,
            **submission_options,
        )


async def test_last_allowance_admits_exactly_one_concurrent_new_submission(
    allowance_account,
):
    user_id, sessions, _ = allowance_account
    dispatch = AsyncMock(return_value=object())
    barrier = asyncio.Barrier(2)

    async def attempt():
        await barrier.wait()
        try:
            return await submit(sessions, user_id, dispatch)
        except ResearchAllowanceExhausted:
            return None

    accepted = await asyncio.gather(attempt(), attempt())
    assert sum(result is not None for result in accepted) == 1
    dispatch.assert_awaited_once()
    async with sessions() as observer:
        assert len(await ResearchJobRepository(observer).get_by_user(user_id)) == 1
        allowance = await ResearchAllowanceRepository(observer).get(user_id)
        assert allowance.remaining == 0 and allowance.runs_consumed == 1
        events = list((await observer.scalars(select(ResearchAllowanceEvent))).all())
        assert len(events) == 1 and events[0].delta == -1


async def test_concurrent_response_loss_replays_share_job_and_charge(allowance_account):
    user_id, sessions, _ = allowance_account
    dispatch = AsyncMock(return_value=object())
    key = uuid4()
    first, second = await asyncio.gather(
        submit(sessions, user_id, dispatch, submission_id=key),
        submit(sessions, user_id, dispatch, submission_id=key),
    )
    assert first.job.id == second.job.id
    assert sorted([first.replayed, second.replayed]) == [False, True]
    dispatch.assert_awaited_once()
    async with sessions() as observer:
        assert (
            await ResearchAllowanceRepository(observer).get(user_id)
        ).runs_consumed == 1


async def test_replay_keeps_original_workflow_after_defaults_change(
    allowance_account,
):
    user_id, sessions, path = allowance_account
    key = uuid4()
    async with sessions() as session:
        original = await ResearchJobRepository(session).create(
            ResearchJob(
                user_id=user_id,
                ticker="AAPL",
                workflow_version=ResearchJobWorkflowVersion.FINANCIAL_MEMO_V1,
                submission_id=key,
                # Legacy digest for AAPL with omitted prompt, uploads and configuration.
                submission_digest=(
                    "d9246d3b0e37b48fd87bd894d0b9bc4182b892b1d3b14c50bcfc0fd69417cff6"
                ),
            )
        )
        await session.commit()
    path.unlink()
    dispatch = AsyncMock()

    replay = await submit(sessions, user_id, dispatch, submission_id=key)

    assert replay.replayed is True and replay.job.id == original.id
    assert replay.job.workflow_version == ResearchJobWorkflowVersion.FINANCIAL_MEMO_V1
    dispatch.assert_not_awaited()
    async with sessions() as observer:
        allowance = await ResearchAllowanceRepository(observer).get(user_id)
        assert allowance.remaining == 1 and allowance.runs_consumed == 0


async def test_mismatched_replay_rejected_without_changing_original_job(
    allowance_account,
):
    user_id, sessions, _ = allowance_account
    key = uuid4()
    dispatch = AsyncMock(return_value=object())
    first = await submit(sessions, user_id, dispatch, submission_id=key)
    with pytest.raises(SubmissionIdentityConflict):
        await submit(sessions, user_id, dispatch, submission_id=key, ticker="MSFT")
    async with sessions() as observer:
        jobs = await ResearchJobRepository(observer).get_by_user(user_id)
        assert [job.id for job in jobs] == [first.job.id]
        assert (
            await ResearchAllowanceRepository(observer).get(user_id)
        ).runs_consumed == 1
    dispatch.assert_awaited_once()


async def test_rolled_back_creation_charges_nothing_and_same_key_can_retry(
    allowance_account,
):
    user_id, sessions, _ = allowance_account
    dispatch = AsyncMock()
    key = uuid4()
    with pytest.raises(DataError):
        await submit(
            sessions, user_id, dispatch, submission_id=key, ticker="TICKER_TOO_LONG"
        )
    async with sessions() as observer:
        assert (await ResearchAllowanceRepository(observer).get(user_id)).remaining == 1
        assert (
            list((await observer.scalars(select(SecRetrievalConfiguration))).all())
            == []
        )
        assert await ResearchJobRepository(observer).get_by_user(user_id) == []
    dispatch.assert_not_awaited()
    accepted = await submit(sessions, user_id, dispatch, submission_id=key)
    assert accepted.job.submission_id == key


async def test_preacceptance_file_failure_does_not_cache_rejection(
    allowance_account, allowance_configuration
):
    user_id, sessions, path = allowance_account
    path.unlink()
    key = uuid4()
    dispatch = AsyncMock()
    with pytest.raises(FileNotFoundError):
        await submit(sessions, user_id, dispatch, submission_id=key)
    path.write_text(allowance_configuration)
    accepted = await submit(sessions, user_id, dispatch, submission_id=key)
    assert accepted.job.submission_id == key and accepted.replayed is False
    dispatch.assert_awaited_once()


async def test_concurrent_restoration_retains_history_and_fresh_attempt_charges(
    allowance_account,
):
    user_id, sessions, _ = allowance_account
    dispatch = AsyncMock(side_effect=OSError("queue unavailable"))
    original = await submit(sessions, user_id, dispatch)

    async def restore(reason):
        async with sessions() as session:
            result = await ResearchAllowanceRepository(session).adjust(
                user_id, delta=1, reason=reason, operator="test-operator"
            )
            await session.commit()
            return result

    await asyncio.gather(
        restore("Restore failed attempt"), restore("Additional pilot allowance")
    )
    fresh = await submit(sessions, user_id, AsyncMock())
    assert fresh.job.id != original.job.id
    async with sessions() as observer:
        allowance = await ResearchAllowanceRepository(observer).get(user_id)
        assert (allowance.run_limit, allowance.runs_consumed, allowance.remaining) == (
            3,
            2,
            1,
        )
        assert len(await ResearchJobRepository(observer).get_by_user(user_id)) == 2
        events = list((await observer.scalars(select(ResearchAllowanceEvent))).all())
        assert sorted(event.delta for event in events) == [-1, -1, 1, 1]
        assert {event.reason for event in events if event.delta == 1} == {
            "Restore failed attempt",
            "Additional pilot allowance",
        }


async def test_missing_allowance_is_exhausted_and_operator_can_provision(
    allowance_account,
):
    _, sessions, _ = allowance_account
    async with sessions() as session:
        user = UserTable(
            is_trial=False,
            username="unprovisioned",
            email="none@example.com",
            hashed_password="hash",
        )
        session.add(user)
        await session.commit()
        user_id = user.id
    dispatch = AsyncMock()
    with pytest.raises(ResearchAllowanceExhausted):
        await submit(sessions, user_id, dispatch)
    dispatch.assert_not_awaited()
    async with sessions() as session:
        result = await ResearchAllowanceRepository(session).adjust(
            user_id,
            delta=2,
            reason="Initial operator allowance",
            operator="test-operator",
        )
        await session.commit()
        assert result.remaining == 2
    await submit(sessions, user_id, dispatch)
    dispatch.assert_awaited_once()


async def test_charge_persistence_failure_rolls_back_job_configuration_and_allowance(
    allowance_account,
):
    user_id, sessions, _ = allowance_account
    async with sessions() as session:
        await session.execute(
            text("""
            CREATE FUNCTION reject_test_charge() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'charge write rejected' USING ERRCODE = '23514'; END;
            $$ LANGUAGE plpgsql
        """)
        )
        await session.execute(
            text("""
            CREATE TRIGGER reject_test_charge BEFORE INSERT ON research_allowance_events
            FOR EACH ROW EXECUTE FUNCTION reject_test_charge()
        """)
        )
        await session.commit()
    dispatch = AsyncMock()
    key = uuid4()
    with pytest.raises(IntegrityError, match="charge write rejected"):
        await submit(sessions, user_id, dispatch, submission_id=key)
    async with sessions() as observer:
        assert (await ResearchAllowanceRepository(observer).get(user_id)).remaining == 1
        assert await ResearchJobRepository(observer).get_by_user(user_id) == []
        assert (
            list((await observer.scalars(select(SecRetrievalConfiguration))).all())
            == []
        )
        await observer.execute(
            text("DROP TRIGGER reject_test_charge ON research_allowance_events")
        )
        await observer.execute(text("DROP FUNCTION reject_test_charge()"))
        await observer.commit()
    dispatch.assert_not_awaited()
    accepted = await submit(sessions, user_id, dispatch, submission_id=key)
    assert accepted.job.submission_id == key
