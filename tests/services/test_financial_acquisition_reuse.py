"""Category freshness and immutable selection through memo acquisition."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.external_apis.adapters.fmp import FMPProvider
from app.external_apis.adapters.request_budget import ProviderRequestBudget
from app.domain.financial_acquisitions import FinancialAcquisitionPolicy
from app.services.research_jobs.financial_evidence.acquisition_sync import (
    FinancialAcquisitionSynchronizer,
    FinancialPreparationDeadline,
)
from database.research_jobs.models import ResearchJob
from database.crud.financial.acquisitions import FinancialAcquisitionRepository


class Clock:
    def __init__(self):
        self.now = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@asynccontextmanager
async def unlocked(key):
    yield


def selector(sessions, client, now=None):
    """Select categories as financial preparation does, under one budget and deadline."""

    @asynccontextmanager
    async def providers():
        yield FMPProvider(apikey="test", client=client)

    service = FinancialAcquisitionSynchronizer(
        session_factory=sessions,
        provider_session=providers,
        lock_factory=unlocked,
        now=now or Clock(),
    )
    return partial(
        service.acquire_and_select,
        request_budget=ProviderRequestBudget(max_requests=100, max_concurrency=2),
        deadline=FinancialPreparationDeadline(asyncio.timeout(None)),
    )


async def setup_jobs(session, job_id, count=2, policy=None):
    job = await session.get(ResearchJob, job_id)
    owner_id = job.user_id
    ids = [job_id]
    for _ in range(count - 1):
        new_job = ResearchJob(
            id=uuid4(),
            user_id=owner_id,
            ticker="AAPL",
            status="running",
            doc_upload=False,
        )
        session.add(new_job)
        ids.append(new_job.id)
    await session.flush()
    for selected_id in ids:
        repository = FinancialAcquisitionRepository(session)
        await repository.pin_policy(
            selected_id, owner_id, policy or FinancialAcquisitionPolicy()
        )
        await repository.request_ttm_companies(selected_id, owner_id, ["AAPL"])
    await session.commit()
    return (
        owner_id,
        ids,
        async_sessionmaker(session.bind.engine, expire_on_commit=False),
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_each_new_job_fetches_quote_but_redelivery_keeps_selected_quote(
    get_session, valid_research_job_id
):
    owner, jobs, sessions = await setup_jobs(get_session, valid_research_job_id)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200, json=[{"symbol": "AAPL", "price": len(requests) * 100}]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client)
        first = await select(jobs[0], owner, "quote")
        repeated = await select(jobs[0], owner, "quote")
        second = await select(jobs[1], owner, "quote")
    assert first == repeated
    assert first.payloads[0].raw_data[0]["price"] == 100
    assert second.payloads[0].raw_data[0]["price"] == 200
    assert len(requests) == 2


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "category,seconds,requests_per_fetch",
    [
        ("statement_history", 86400, 6),
        ("peer_set", 604800, 1),
        ("ttm", 3600, 1),
    ],
)
async def test_category_expiry_is_exclusive_and_clones_keep_original_lineage(
    get_session, valid_research_job_id, category, seconds, requests_per_fetch
):
    owner, jobs, sessions = await setup_jobs(
        get_session, valid_research_job_id, count=4
    )
    requests = []
    clock = Clock()

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("stock-peers"):
            data = [{"symbol": "MSFT"}]
        elif request.url.path.endswith("key-metrics-ttm"):
            data = [{"symbol": "AAPL", "roeTTM": 0.2}]
        else:
            data = []
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client, clock)
        original = await select(jobs[0], owner, category)
        clock.now += timedelta(seconds=seconds - 1)
        clone = await select(jobs[1], owner, category)
        clone_twice = await select(jobs[2], owner, category)
        assert len(requests) == requests_per_fetch
        assert clone.freshness.checked_at == original.freshness.checked_at
        assert clone_twice.freshness.source_check_id == original.freshness.id
        assert clone_twice.category == original.category == category
        if category == "statement_history":
            assert [row.source_provider_payload_id for row in clone_twice.payloads] == [
                row.id for row in original.payloads
            ]
            assert [row.observed_at for row in clone_twice.payloads] == [
                row.observed_at for row in original.payloads
            ]
        if category == "peer_set":
            assert clone_twice.peer_set.source_peer_set_id == original.peer_set.id
            assert clone_twice.peer_set.observed_at == original.peer_set.observed_at
        if category == "ttm":
            assert clone_twice.ttm.source_ttm_snapshot_id == original.ttm.id
            assert clone_twice.ttm.observed_at == original.ttm.observed_at
            assert clone_twice.ttm.requested_at == original.ttm.requested_at
        clock.now += timedelta(seconds=1)
        refreshed = await select(jobs[3], owner, category)
        pinned = await select(jobs[0], owner, category)
    assert pinned == original
    assert len(requests) == 2 * requests_per_fetch
    assert refreshed.freshness.checked_at == clock.now
    assert (
        refreshed.freshness.content_changed_at == original.freshness.content_changed_at
    )
    assert (
        refreshed.freshness.reporting_period_changed_at
        == original.freshness.reporting_period_changed_at
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_expired_statement_refresh_records_content_and_period_changes(
    get_session, valid_research_job_id
):
    owner, jobs, sessions = await setup_jobs(
        get_session, valid_research_job_id, count=3
    )
    clock = Clock()
    window = timedelta(seconds=FinancialAcquisitionPolicy().statements_max_age_seconds)
    row = {
        "symbol": "AAPL",
        "period": "FY",
        "fiscalYear": "2025",
        "date": "2025-12-31",
        "filingDate": "2026-02-01",
        "revenue": 100,
        "reportedCurrency": "USD",
    }

    def respond(request):
        return httpx.Response(
            200, json=[row] if request.url.params["period"] == "annual" else []
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client, clock)
        original = await select(jobs[0], owner, "statement_history")
        row["revenue"] = 101
        clock.now += window
        corrected = await select(jobs[1], owner, "statement_history")
        row.update(
            date="2026-09-30", fiscalYear="2026", period="FY", filingDate="2026-10-18"
        )
        clock.now += window
        new_period = await select(jobs[2], owner, "statement_history")
    assert original.freshness.latest_filing_at == datetime(
        2026, 2, 1, tzinfo=timezone.utc
    )
    assert corrected.freshness.content_changed_at == corrected.freshness.checked_at
    assert (
        corrected.freshness.reporting_period_changed_at
        == original.freshness.reporting_period_changed_at
    )
    assert new_period.freshness.reporting_period_changed_at == clock.now
    assert (
        new_period.freshness.reporting_periods != original.freshness.reporting_periods
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_selected_peer_request_failure_is_final_on_redelivery(
    get_session, valid_research_job_id
):
    from app.domain.financial_acquisitions import PeerSetRequestFailure

    owner, jobs, sessions = await setup_jobs(get_session, valid_research_job_id)
    async with sessions() as session, session.begin():
        selected = await FinancialAcquisitionRepository(
            session
        ).select_peer_set_failure(
            jobs[0],
            owner,
            PeerSetRequestFailure(
                provider="FMP",
                subject_symbol="AAPL",
                requested_at=Clock()(),
                failure_kind="transport",
                retryable=True,
            ),
        )

    def no_request(request):
        pytest.fail("Selected Peer Set failure must not reacquire")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_request)) as client:
        select = selector(sessions, client)
        saved = await select(jobs[0], owner, "peer_set")
    assert saved.peer_set_failure == selected
    assert saved.peer_set is None
    assert saved.freshness is None


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "category,seconds",
    [("statement_history", 86400), ("peer_set", 604800), ("ttm", 3600), ("quote", 0)],
)
async def test_refresh_bypasses_a_warm_http_cache_before_recording_check(
    get_session, valid_research_job_id, category, seconds
):
    import hishel
    from hishel.httpx import AsyncCacheTransport
    from fakeredis.aioredis import FakeRedis

    owner, jobs, sessions = await setup_jobs(get_session, valid_research_job_id)
    requests = []
    clock = Clock()

    def respond(request):
        requests.append(request)
        if request.url.path.rstrip("/").endswith("quote"):
            data = [{"symbol": "AAPL", "price": 200}]
        elif request.url.path.endswith("stock-peers"):
            data = [{"symbol": "MSFT"}]
        else:
            data = []
        return httpx.Response(
            200, json=data, headers={"Cache-Control": "public, max-age=604800"}
        )

    async with FakeRedis() as redis:
        transport = AsyncCacheTransport(
            httpx.MockTransport(respond), storage=hishel.AsyncRedisStorage(client=redis)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            select = selector(sessions, client, clock)
            original = await select(jobs[0], owner, category)
            first_requests = list(requests)
            for request in first_requests:
                await client.get(request.url)
                cached = await client.get(request.url)
                assert cached.extensions["hishel_from_cache"] is True
            before_refresh = len(requests)
            clock.now += timedelta(seconds=seconds)
            refreshed = await select(jobs[1], owner, category)
    assert len(requests) == before_refresh + len(first_requests)
    assert refreshed.freshness.checked_at == clock.now
    assert refreshed.freshness.source_check_id is None
    assert refreshed.freshness.content_digest == original.freshness.content_digest
    assert (
        refreshed.freshness.content_changed_at == original.freshness.content_changed_at
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_ttm_request_failure_is_pinned_but_never_reused_across_jobs(
    get_session, valid_research_job_id
):
    owner, jobs, sessions = await setup_jobs(
        get_session, valid_research_job_id, count=3
    )
    requests = []

    def respond(request):
        requests.append(request)
        return (
            httpx.Response(403, json={"error": "unavailable"})
            if len(requests) == 1
            else httpx.Response(200, json=[])
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client)
        failure = await select(jobs[0], owner, "ttm")
        replayed = await select(jobs[0], owner, "ttm")
        unavailable = await select(jobs[1], owner, "ttm")
        reused_unavailable = await select(jobs[2], owner, "ttm")
    assert failure == replayed
    assert failure.ttm.status == "request_failed"
    assert failure.freshness is None
    assert len(requests) == 2
    assert unavailable.ttm.status == "unavailable"
    assert reused_unavailable.ttm.source_ttm_snapshot_id == unavailable.ttm.id


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "category,policy_field",
    [
        ("statement_history", "statements_max_age_seconds"),
        ("peer_set", "peer_set_max_age_seconds"),
        ("ttm", "ttm_max_age_seconds"),
    ],
)
async def test_saved_policy_controls_category_window(
    get_session, valid_research_job_id, category, policy_field
):
    policy = FinancialAcquisitionPolicy.model_validate({policy_field: 5})
    owner, jobs, sessions = await setup_jobs(
        get_session, valid_research_job_id, count=3, policy=policy
    )
    clock = Clock()
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client, clock)
        original = await select(jobs[0], owner, category)
        count = len(requests)
        clock.now += timedelta(seconds=4)
        reused = await select(jobs[1], owner, category)
        assert len(requests) == count
        assert reused.freshness.checked_at == original.freshness.checked_at
        clock.now += timedelta(seconds=1)
        refreshed = await select(jobs[2], owner, category)
    assert len(requests) == 2 * count
    assert refreshed.freshness.checked_at == clock.now


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_owned_terminal_replay_is_read_only_and_new_terminal_work_is_rejected(
    get_session, valid_research_job_id
):
    from sqlalchemy import update

    owner, jobs, sessions = await setup_jobs(get_session, valid_research_job_id)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[{"symbol": "AAPL", "price": 200}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client)
        selected = await select(jobs[0], owner, "quote")
        async with sessions() as session, session.begin():
            await session.execute(
                update(ResearchJob)
                .where(ResearchJob.id.in_(jobs))
                .values(status="completed")
            )
        replayed = await select(jobs[0], owner, "quote")
        with pytest.raises(ValueError, match="active"):
            await select(jobs[1], owner, "quote")
        with pytest.raises(ValueError, match="user"):
            await select(jobs[0], uuid4(), "quote")
    assert replayed == selected
    assert len(requests) == 1


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_concurrent_deliveries_recover_one_atomic_quote_selection(
    get_session, valid_research_job_id
):

    owner, jobs, sessions = await setup_jobs(
        get_session, valid_research_job_id, count=1
    )
    arrived = asyncio.Event()
    count = 0

    async def respond(request):
        nonlocal count
        count += 1
        price = count * 100
        if count == 2:
            arrived.set()
        await arrived.wait()
        return httpx.Response(200, json=[{"symbol": "AAPL", "price": price}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        select = selector(sessions, client)
        async with asyncio.timeout(10):
            first, second = await asyncio.gather(
                select(jobs[0], owner, "quote"),
                select(jobs[0], owner, "quote"),
            )
        replayed = await select(jobs[0], owner, "quote")
    assert count == 2
    assert first == second == replayed
    assert len(first.payloads) == 1
