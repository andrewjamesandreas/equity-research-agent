"""Recoverable preparation through selected financial evidence, with fake HTTP."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import httpx
import pytest
from redis.exceptions import LockNotOwnedError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.external_apis.adapters.fmp import FMPProvider, ttm
from app.external_apis.adapters.fmp.acquisition import FMPAcquisition
from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory,
    FinancialAcquisitionPolicy,
    FinancialAvailabilityFailure,
    FinancialUnavailable,
    FinancialUnavailableReason,
)
from app.domain.financial_analysis_sets import FinancialAnalysisSet
from app.services.research_jobs.financial_evidence.acquisition_sync import (
    FinancialAcquisitionSynchronizer,
    FinancialPreparationDeadline,
)
from app.services.research_jobs.financial_evidence.preparation import (
    FinancialPreparationService,
)
from database.research_jobs.models import ResearchJob
from database.crud.financial.acquisitions import FinancialAcquisitionRepository


@asynccontextmanager
async def unlocked(key):
    yield


async def published_preparation(service, job, owner):
    """Deliver through the production path and return the published interpretation."""
    outcome = await service.prepare_availability(job, owner, lock_job=unlocked)
    assert isinstance(outcome, FinancialAnalysisSet), outcome
    return outcome.content.preparation


async def save_policy(sessions, job, owner, policy):
    """Save a non-default acquisition policy that delivery then recovers."""
    async with sessions() as session, session.begin():
        await FinancialAcquisitionRepository(session).pin_policy(job, owner, policy)


def response_for(request):
    symbol = request.url.params["symbol"]
    endpoint = request.url.path.rstrip("/").rsplit("/", 1)[-1]
    if endpoint == "stock-peers":
        data = [{"symbol": "MSFT"}, {"symbol": "MSFT"}, {"symbol": "AAPL"}]
    elif endpoint == "key-metrics-ttm":
        data = [{"symbol": symbol, "roeTTM": 0.2}]
    elif endpoint == "quote":
        data = [{"symbol": symbol, "price": 123}]
    elif request.url.params["period"] == "annual":
        data = []
    else:
        data = [
            {
                "symbol": symbol,
                "date": "2026-03-31",
                "filingDate": "2026-05-01",
                "period": "Q1",
                "fiscalYear": "2026",
                "revenue": 100,
                "reportedCurrency": "USD",
            }
        ]
    return httpx.Response(200, json=data)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_preparation_bounds_concurrency_and_replays_exact_selections_without_new_requests(
    get_session, valid_research_job_id
):
    job = await get_session.get(ResearchJob, valid_research_job_id)
    owner = job.user_id
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    requests = []
    active = peak = 0

    async def respond(request):
        nonlocal active, peak
        requests.append(request)
        active += 1
        peak = max(active, peak)
        # Hold each response long enough for admitted requests to overlap.
        await asyncio.sleep(0.05)
        active -= 1
        return response_for(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        @asynccontextmanager
        async def providers():
            yield FMPProvider(apikey="test", client=client)

        synchronizer = FinancialAcquisitionSynchronizer(
            session_factory=sessions,
            provider_session=providers,
            lock_factory=unlocked,
            now=lambda: datetime.now(timezone.utc),
        )
        service = FinancialPreparationService(
            session_factory=sessions, synchronizer=synchronizer
        )
        await save_policy(
            sessions,
            valid_research_job_id,
            owner,
            FinancialAcquisitionPolicy(max_provider_retries=0, max_concurrency=2),
        )
        first = await published_preparation(service, valid_research_job_id, owner)
        repeated = await published_preparation(service, valid_research_job_id, owner)
    assert peak == 2
    assert first == repeated
    assert first.inputs.quote.market_price == 123
    assert len(first.inputs.financial_drafts) == 3
    assert first.peer_set.request_symbols == ("MSFT",)
    assert {snapshot.symbol for snapshot in first.ttm_snapshots} == {"AAPL", "MSFT"}
    assert len(requests) == 10


@pytest.fixture
async def preparation(get_session, valid_research_job_id):
    job = await get_session.get(ResearchJob, valid_research_job_id)
    owner = job.user_id
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    class Scenario:
        def __init__(self):
            self.requests = []
            self.respond = response_for

        async def handle(self, request):
            self.requests.append(request)
            result = self.respond(request)
            if hasattr(result, "__await__"):
                result = await result
            return result

    scenario = Scenario()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(scenario.handle)
    ) as client:

        @asynccontextmanager
        async def providers():
            yield FMPProvider(apikey="test", client=client)

        sync = FinancialAcquisitionSynchronizer(
            session_factory=sessions,
            provider_session=providers,
            lock_factory=unlocked,
            now=lambda: datetime.now(timezone.utc),
        )
        service = FinancialPreparationService(
            session_factory=sessions, synchronizer=sync
        )
        yield service, valid_research_job_id, owner, sessions, scenario


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_interrupted_quote_resumes_statements_and_ignores_unselected_payload(
    preparation,
):
    from app.domain.financial_payloads import ProviderIdentity
    from database.financial.provider_payloads import BronzeProviderPayload

    service, job, owner, sessions, scenario = preparation

    def fail_quote(request):
        if request.url.path.rstrip("/").endswith("quote"):
            raise RuntimeError("delivery interrupted")
        return response_for(request)

    scenario.respond = fail_quote
    with pytest.raises(RuntimeError, match="interrupted"):
        await published_preparation(service, job, owner)
    async with sessions() as session, session.begin():
        saved = await FinancialAcquisitionRepository(session).get_for_research_job(
            job, owner
        )
        assert saved.statement_history is not None
        assert saved.quote is None
        session.add(
            BronzeProviderPayload(
                research_job_id=job,
                provider=ProviderIdentity.FMP,
                domain="financial",
                dataset="income-statement",
                symbol="AAPL",
                request_params={},
                raw_data={"invalid": "orphan"},
            )
        )
    scenario.respond = response_for
    ready = await published_preparation(service, job, owner)
    assert ready.inputs.quote.market_price == 123
    assert (
        len(
            [
                request
                for request in scenario.requests
                if "statement" in request.url.path
            ]
        )
        == 6
    )
    assert len(ready.selections.statement_history.payload_ids) == 6


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_empty_peers_and_unavailable_subject_ttm_still_ready(preparation):
    service, job, owner, sessions, scenario = preparation

    def respond(request):
        return (
            httpx.Response(200, json=[])
            if request.url.path.rstrip("/").endswith(("stock-peers", "key-metrics-ttm"))
            else response_for(request)
        )

    scenario.respond = respond
    result = await published_preparation(service, job, owner)
    assert result.peer_set.request_symbols == ()
    assert result.selections.peer_set is not None
    assert result.selections.peer_set_failure is None
    assert result.ttm_snapshots[0].unavailable_reason == "coverage_unavailable"


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("endpoint", ["income-statement", "quote"])
async def test_required_http_failure_records_unavailability_before_peers(
    preparation, endpoint
):
    service, job, owner, sessions, scenario = preparation

    def respond(request):
        return (
            httpx.Response(403, json={"error": "denied"})
            if request.url.path.rstrip("/").endswith(endpoint)
            else response_for(request)
        )

    scenario.respond = respond
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(max_provider_retries=0)
    )
    outcome = await service.prepare_availability(job, owner, lock_job=unlocked)
    assert outcome == FinancialUnavailable(
        research_job_id=job,
        failure=FinancialAvailabilityFailure(
            FinancialUnavailableReason.ACCESS_DENIED,
            FinancialAcquisitionCategory.STATEMENTS
            if endpoint == "income-statement"
            else FinancialAcquisitionCategory.QUOTE,
            403,
        ),
    )
    assert not any(
        request.url.path.rstrip("/").endswith("stock-peers")
        for request in scenario.requests
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_cancellation_resumes_only_unfinished_peer_request(preparation):
    import asyncio

    service, job, owner, sessions, scenario = preparation
    reached_peer = asyncio.Event()

    async def interrupt_peer(request):
        if (
            request.url.path.endswith("key-metrics-ttm")
            and request.url.params["symbol"] == "MSFT"
        ):
            reached_peer.set()
            await asyncio.Event().wait()
        return response_for(request)

    scenario.respond = interrupt_peer
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(max_concurrency=1)
    )
    task = asyncio.create_task(published_preparation(service, job, owner))
    await asyncio.wait_for(reached_peer.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with sessions() as session:
        saved = await FinancialAcquisitionRepository(session).get_for_research_job(
            job, owner
        )
    assert [
        (item.symbol, item.outcome is not None) for item in saved.ttm_companies
    ] == [("AAPL", True), ("MSFT", False)]
    before = len(scenario.requests)
    scenario.respond = response_for
    ready = await published_preparation(service, job, owner)
    assert len(scenario.requests) == before + 1
    assert scenario.requests[-1].url.params["symbol"] == "MSFT"
    assert len(ready.ttm_snapshots) == 2


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_concurrent_deliveries_select_identical_payloads(preparation):
    import asyncio
    from sqlalchemy import func, select
    from database.financial.provider_payloads import (
        BronzeProviderPayload,
        BronzeTtmSnapshot,
    )

    service, job, owner, sessions, scenario = preparation
    results = await asyncio.gather(
        published_preparation(service, job, owner),
        published_preparation(service, job, owner),
    )
    assert results[0] == results[1]
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BronzeProviderPayload)
                .where(BronzeProviderPayload.research_job_id == job)
            )
            == 7
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BronzeTtmSnapshot)
                .where(BronzeTtmSnapshot.research_job_id == job)
            )
            == 2
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_malformed_peer_response_remains_integrity_error(preparation):
    service, job, owner, sessions, scenario = preparation

    def respond(request):
        return (
            httpx.Response(200, json={"malformed": True})
            if request.url.path.endswith("stock-peers")
            else response_for(request)
        )

    scenario.respond = respond
    # A peer worker failure is grouped by structured concurrency.
    with pytest.raises((ValueError, ExceptionGroup)):
        await published_preparation(service, job, owner)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_invalid_ownership_raises_before_any_provider_request(preparation):
    service, job, owner, sessions, scenario = preparation
    with pytest.raises(PermissionError):
        await published_preparation(service, job, uuid4())
    assert scenario.requests == []


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_actual_request_budget_counts_all_statement_endpoints(preparation):
    from app.external_apis.adapters.request_budget import ProviderRequestBudgetExceeded

    service, job, owner, sessions, scenario = preparation
    await save_policy(
        sessions,
        job,
        owner,
        FinancialAcquisitionPolicy(max_requests=3, max_concurrency=1),
    )
    with pytest.raises(ProviderRequestBudgetExceeded):
        await published_preparation(service, job, owner)
    assert len(scenario.requests) == 3


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("optional", ["stock-peers", "key-metrics-ttm"])
async def test_temporary_optional_failures_obey_saved_retry_count_and_replay(
    preparation, optional, monkeypatch
):
    service, job, owner, sessions, scenario = preparation
    delay = AsyncMock()
    monkeypatch.setattr(FMPAcquisition._get.retry, "sleep", delay)
    monkeypatch.setattr(ttm, "asyncio", SimpleNamespace(sleep=delay))
    attempts = 0

    def respond(request):
        nonlocal attempts
        if request.url.path.endswith(optional):
            attempts += 1
            return httpx.Response(503, json={"error": "unavailable"})
        return response_for(request)

    scenario.respond = respond
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(max_provider_retries=1)
    )
    result = await published_preparation(service, job, owner)
    expected_requests = 1 if optional == "stock-peers" else 2
    assert attempts == 2 * expected_requests
    assert delay.await_args_list == [call(2)] * expected_requests
    count = len(scenario.requests)
    assert await published_preparation(service, job, owner) == result
    assert len(scenario.requests) == count
    if optional == "stock-peers":
        assert result.peer_set is None
        assert result.selections.peer_set_failure.http_status == 503
        assert result.selections.peer_set_failure.retryable is True
        assert {item.symbol for item in result.selections.ttm_companies} == {"AAPL"}
    else:
        assert all(
            company.outcome.http_status == 503
            for company in result.selections.ttm_companies
        )
        assert all(
            snapshot.unavailable_reason == "request_failed"
            for snapshot in result.ttm_snapshots
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_optional_work_cannot_convert_request_budget_exhaustion_to_gap(
    preparation,
):
    from app.external_apis.adapters.request_budget import ProviderRequestBudgetExceeded

    service, job, owner, sessions, scenario = preparation
    await save_policy(
        sessions,
        job,
        owner,
        FinancialAcquisitionPolicy(max_requests=8, max_concurrency=1),
    )
    with pytest.raises(ExceptionGroup) as failure:
        await published_preparation(service, job, owner)
    assert all(
        isinstance(error, ProviderRequestBudgetExceeded)
        for error in failure.value.exceptions
    )
    assert len(scenario.requests) == 8
    async with sessions() as session:
        saved = await FinancialAcquisitionRepository(session).get_for_research_job(
            job, owner
        )
    assert all(company.outcome is None for company in saved.ttm_companies)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_custom_saved_history_window_applies_to_detached_inputs(preparation):
    service, job, owner, sessions, scenario = preparation

    def respond(request):
        if "statement" not in request.url.path:
            return response_for(request)
        if request.url.params["period"] == "quarter":
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json=[
                {
                    "symbol": "AAPL",
                    "period": "FY",
                    "fiscalYear": str(year),
                    "date": f"{year}-12-31",
                    "filingDate": f"{year + 1}-02-01",
                    "reportedCurrency": "USD",
                    "revenue": 100,
                }
                for year in range(2020, 2026)
            ],
        )

    scenario.respond = respond
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(annual_observations=2)
    )
    result = await published_preparation(service, job, owner)
    assert {draft.fiscal_year for draft in result.inputs.financial_drafts} == {
        2024,
        2025,
    }
    assert len(result.inputs.financial_drafts) == 6


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_corrupt_saved_payload_selection_is_not_coverage_gap(preparation):
    from sqlalchemy import delete, text
    from database.financial.acquisitions import FinancialPayloadSelectionMember

    service, job, owner, sessions, scenario = preparation
    result = await published_preparation(service, job, owner)
    async with sessions() as session, session.begin():
        # Simulate damaged historical state in this isolated test schema only.
        await session.execute(
            text(
                "ALTER TABLE financial_payload_selection_members DISABLE TRIGGER financial_payload_selection_members_immutable"
            )
        )
        await session.execute(
            delete(FinancialPayloadSelectionMember).where(
                FinancialPayloadSelectionMember.selection_id
                == result.selections.statement_history.id,
                FinancialPayloadSelectionMember.payload_id
                == result.selections.statement_history.payload_ids[0],
            )
        )
        await session.execute(
            text(
                "ALTER TABLE financial_payload_selection_members ENABLE TRIGGER financial_payload_selection_members_immutable"
            )
        )
    before = len(scenario.requests)
    with pytest.raises(ValueError, match="selection is incomplete"):
        await published_preparation(service, job, owner)
    assert len(scenario.requests) == before


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_peer_transport_failure_preserves_absent_response(preparation):
    service, job, owner, sessions, scenario = preparation

    def respond(request):
        if request.url.path.endswith("stock-peers"):
            raise httpx.ConnectError("private diagnostic", request=request)
        return response_for(request)

    scenario.respond = respond
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(max_provider_retries=0)
    )
    result = await published_preparation(service, job, owner)
    failure = result.selections.peer_set_failure
    assert failure.failure_kind == "transport"
    assert failure.observed_at is None and failure.http_status is None
    assert "private diagnostic" not in result.model_dump_json()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_saved_timeout_includes_waiting_for_policy_row_lock(preparation):
    import asyncio
    from sqlalchemy import select

    service, job, owner, sessions, scenario = preparation
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(timeout_seconds=0.1)
    )
    async with sessions() as lock_holder, lock_holder.begin():
        await lock_holder.scalar(
            select(ResearchJob).where(ResearchJob.id == job).with_for_update()
        )
        task = asyncio.create_task(published_preparation(service, job, owner))
        # Independent watchdog fails if preparation ignores its own saved timeout.
        done, pending = await asyncio.wait({task}, timeout=1)
        if pending:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert done, (
            "Preparation ignored its saved timeout while waiting for the job lock"
        )
        with pytest.raises(TimeoutError):
            task.result()
    assert scenario.requests == []
    async with sessions() as session:
        saved = await FinancialAcquisitionRepository(session).get_for_research_job(
            job, owner
        )
    assert saved.statement_history is None
    assert saved.quote is None
    assert saved.ttm_companies == ()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_implicit_delivery_recovers_custom_policy_published_while_waiting(
    preparation,
):
    import asyncio
    from sqlalchemy import event

    service, job, owner, sessions, scenario = preparation
    policy = FinancialAcquisitionPolicy(annual_observations=2, max_provider_retries=0)
    lock_requested = asyncio.Event()
    engine = sessions.kw["bind"]

    def observe_lock(connection, cursor, statement, parameters, context, executemany):
        if "research_job" in statement and "FOR UPDATE" in statement:
            lock_requested.set()

    async with sessions() as initializer:
        await FinancialAcquisitionRepository(initializer).pin_policy(job, owner, policy)
        # The first pin remains uncommitted and invisible to the implicit delivery.
        event.listen(engine.sync_engine, "before_cursor_execute", observe_lock)
        task = asyncio.create_task(published_preparation(service, job, owner))
        try:
            await asyncio.wait_for(lock_requested.wait(), 10)
            assert not task.done()
            await initializer.commit()
            result = await task
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe_lock)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert result.selections.policy == policy
    assert result.inputs.quote.market_price == 123


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_expired_financial_lock_discards_late_response_and_recovers_terminal_winner(
    preparation, monkeypatch
):
    from database.research_jobs.models import Status

    service, job, owner, sessions, scenario = preparation
    lease_expired = asyncio.Event()
    competing_ttm_started = asyncio.Event()
    unavailable_committed = asyncio.Event()
    lease_count = 0
    quote_requests = 0

    @asynccontextmanager
    async def lock_job(_timeout):
        nonlocal lease_count
        lease_count += 1
        if lease_count == 1:
            try:
                yield
            finally:
                raise LockNotOwnedError("First delivery lost its lease")
        else:
            await lease_expired.wait()
            yield

    record_unavailable = service._record_unavailable

    async def record_after_competing_delivery_starts(job_id, user_id, failure):
        lease_expired.set()
        await competing_ttm_started.wait()
        outcome = await record_unavailable(job_id, user_id, failure)
        async with sessions() as session, session.begin():
            winning_job = await session.get(ResearchJob, job_id)
            winning_job.status = Status.COMPLETED
        unavailable_committed.set()
        return outcome

    async def respond(request):
        nonlocal quote_requests
        endpoint = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        if endpoint == "quote":
            quote_requests += 1
            if quote_requests == 1:
                return httpx.Response(403, json={"message": "private provider detail"})
        if endpoint == "key-metrics-ttm":
            competing_ttm_started.set()
            await unavailable_committed.wait()
        return response_for(request)

    monkeypatch.setattr(
        service, "_record_unavailable", record_after_competing_delivery_starts
    )
    scenario.respond = respond
    await save_policy(
        sessions, job, owner, FinancialAcquisitionPolicy(max_concurrency=1)
    )

    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(
                service.prepare_availability(job, owner, lock_job=lock_job)
            )
            await lease_expired.wait()
            concurrent = tasks.create_task(
                service.prepare_availability(job, owner, lock_job=lock_job)
            )
    request_count = len(scenario.requests)
    replay = await service.prepare_availability(job, owner, lock_job=lock_job)
    with pytest.raises(PermissionError):
        await service.prepare_availability(job, uuid4(), lock_job=lock_job)

    async with sessions() as session:
        saved = await FinancialAcquisitionRepository(session).get_for_research_job(
            job, owner
        )
    assert saved is not None
    assert {company.symbol: company.outcome for company in saved.ttm_companies} == {
        "AAPL": None,
        "MSFT": None,
    }
    assert (
        first.result()
        == concurrent.result()
        == replay
        == FinancialUnavailable(
            research_job_id=job,
            failure=FinancialAvailabilityFailure(
                FinancialUnavailableReason.ACCESS_DENIED,
                FinancialAcquisitionCategory.QUOTE,
                403,
            ),
        )
    )
    assert quote_requests == 2
    assert [
        request.url.params["symbol"]
        for request in scenario.requests
        if request.url.path.endswith("/key-metrics-ttm")
    ] == ["AAPL"]
    assert len(scenario.requests) == request_count


@pytest.mark.parametrize("awaiting_provider", [True, False])
async def test_preparation_deadline_distinguishes_provider_from_local_wait(
    awaiting_provider,
):
    timeout = asyncio.timeout(None)
    deadline = FinancialPreparationDeadline(timeout)
    category = FinancialAcquisitionCategory.STATEMENTS

    with pytest.raises(TimeoutError):
        async with timeout:
            with deadline.acquisition():
                with (
                    deadline.provider(category) if awaiting_provider else nullcontext()
                ):
                    timeout.reschedule(asyncio.get_running_loop().time())
                    await asyncio.Future()

    assert deadline.provider_timeout == (category if awaiting_provider else None)
