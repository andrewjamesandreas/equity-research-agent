"""Owned, retry-safe selection and recovery of financial acquisitions."""

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, insert, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.domain.financial_acquisitions import (
    FinancialAcquisitionPolicy,
    PeerSetRequestFailure,
)
from app.domain.financial_payloads import RawPeerSetPayload, RawTtmSnapshot
from database.financial.provider_payloads import (
    BronzeProviderPayload,
    BronzeTtmSnapshot,
)
from database.financial.peer_sets import BronzePeerSet
from database.financial.acquisitions import (
    FinancialAcquisition,
    FinancialPayloadSelectionMember,
    FinancialTtmSelection,
)
from database.crud.financial.peer_sets import BronzePeerSetRepository
from database.crud.financial.provider_ttm_snapshots import BronzeTtmSnapshotRepository
from database.research_jobs.models import ResearchJob
from database.crud.financial.acquisitions import FinancialAcquisitionRepository


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_saved_policy_recovers_after_session_restart(
    get_session, valid_research_job_id
):
    policy = FinancialAcquisitionPolicy(
        annual_observations=8, quarterly_request_limit=18
    )
    job = await get_session.get(ResearchJob, valid_research_job_id)
    owner_id = job.user_id
    repository = FinancialAcquisitionRepository(get_session)
    saved = await repository.pin_policy(valid_research_job_id, owner_id, policy)
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        recovered = await FinancialAcquisitionRepository(session).get_for_research_job(
            valid_research_job_id, owner_id
        )
    assert recovered == saved
    assert recovered.policy.annual_observations == 8
    assert recovered.policy.quarterly_request_limit == 18
    assert recovered.policy.statements_max_age_seconds == 86400
    assert recovered.policy.peer_set_max_age_seconds == 604800
    assert recovered.policy.ttm_max_age_seconds == 3600
    assert recovered.policy.quote_max_age_seconds == 0
    assert recovered.statement_history is None
    assert recovered.quote is None
    assert recovered.peer_set is None
    assert recovered.ttm_companies == ()


async def _statement_payloads(session, research_job_id):

    rows = [
        BronzeProviderPayload(
            research_job_id=research_job_id,
            provider="FMP",
            domain="financial",
            dataset=dataset,
            symbol="AAPL",
            request_params={"symbol": "AAPL", "period": period, "limit": 12},
            raw_data=[],
        )
        for period in ("annual", "quarter")
        for dataset in (
            "income-statement",
            "balance-sheet-statement",
            "cash-flow-statement",
        )
    ]
    session.add_all(rows)
    await session.flush()
    return tuple(row.id for row in rows)


async def test_statement_history_selects_once_and_rejects_foreign_or_replaced_payloads(
    get_session, valid_research_job_id, other_research_job_id
):
    job = await get_session.get(ResearchJob, valid_research_job_id)
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(job.id, job.user_id, FinancialAcquisitionPolicy())
    payload_ids = await _statement_payloads(get_session, job.id)
    foreign_ids = await _statement_payloads(get_session, other_research_job_id)
    selected = await repository.select_statement_history(
        job.id, job.user_id, payload_ids
    )
    replayed = await repository.select_statement_history(
        job.id, job.user_id, tuple(reversed(payload_ids))
    )
    assert selected == replayed
    assert selected.payload_ids == payload_ids
    with pytest.raises(ValueError, match="conflict"):
        await repository.select_statement_history(job.id, job.user_id, payload_ids[:-1])
    other_job = await get_session.get(ResearchJob, other_research_job_id)
    await repository.pin_policy(
        other_job.id, other_job.user_id, FinancialAcquisitionPolicy()
    )
    with pytest.raises(ValueError, match="owned"):
        await repository.select_statement_history(
            other_job.id, other_job.user_id, payload_ids
        )
    recovered = await repository.get_for_research_job(job.id, job.user_id)
    assert recovered.statement_history == selected
    assert recovered.quote is None
    assert foreign_ids != selected.payload_ids


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_recovery_distinguishes_partial_success_empty_failure_and_unfinished_ttm(
    get_session, valid_research_job_id
):

    job = await get_session.get(ResearchJob, valid_research_job_id)
    owner_id, job_id = job.user_id, job.id
    now = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(job_id, owner_id, FinancialAcquisitionPolicy())
    quote = BronzeProviderPayload(
        research_job_id=job_id,
        provider="FMP",
        domain="market",
        dataset="quote",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        raw_data=[{"price": 200}],
        observed_at=now,
    )
    get_session.add(quote)
    await get_session.flush()
    selected_quote = await repository.select_quote(job_id, owner_id, quote.id)
    peers = await BronzePeerSetRepository(get_session).save_for_research_job(
        job_id,
        RawPeerSetPayload(
            provider="FMP",
            dataset="stock-peers",
            subject_symbol="AAPL",
            request_params={"symbol": "AAPL"},
            observed_at=now,
            raw_data=[{"symbol": symbol} for symbol in ("MSFT", "GOOG", "IBM")],
        ),
    )
    selected_peers = await repository.select_peer_set(job_id, owner_id, peers.id)
    requested = await repository.request_ttm_companies(
        job_id, owner_id, ("AAPL", "MSFT", "GOOG", "IBM")
    )
    assert len(requested) == 4
    assert all(company.outcome is None for company in requested)
    source = BronzeTtmSnapshotRepository(get_session)
    expected = []
    for symbol, status in (
        ("AAPL", "unavailable"),
        ("MSFT", "success"),
        ("GOOG", "request_failed"),
    ):
        failed = status == "request_failed"
        raw = RawTtmSnapshot(
            provider="FMP",
            dataset="key-metrics-ttm",
            symbol=symbol,
            request_params={"symbol": symbol},
            requested_at=now,
            observed_at=None if failed else now,
            status=status,
            raw_data=None
            if failed
            else ([] if status == "unavailable" else [{"roeTTM": 0.2}]),
            http_status=None if failed else 200,
            failure_kind="transport" if failed else None,
            retryable=True if failed else None,
        )
        outcome = await source.save(job_id, raw)
        selected = await repository.select_ttm_outcome(
            job_id, owner_id, symbol, outcome.id
        )
        expected.append(selected)
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        recovered_repository = FinancialAcquisitionRepository(session)
        recovered = await recovered_repository.get_for_research_job(job_id, owner_id)
        assert recovered.quote == selected_quote
        assert recovered.peer_set == selected_peers
        companies = {company.symbol: company for company in recovered.ttm_companies}
        assert companies["AAPL"].outcome.status == "unavailable"
        assert companies["MSFT"].outcome.status == "success"
        assert companies["GOOG"].outcome.status == "request_failed"
        assert companies["GOOG"].outcome.failure_kind == "transport"
        assert companies["IBM"].outcome is None
        for selected in expected:
            assert (
                await recovered_repository.select_ttm_outcome(
                    job_id, owner_id, selected.symbol, selected.outcome.id
                )
                == selected
            )
        assert (
            await recovered_repository.select_quote(job_id, owner_id, quote.id)
            == selected_quote
        )
        assert (
            await recovered_repository.select_peer_set(job_id, owner_id, peers.id)
            == selected_peers
        )
        with pytest.raises(ValueError, match="conflict"):
            await recovered_repository.select_peer_set_failure(
                job_id,
                owner_id,
                PeerSetRequestFailure(
                    provider="FMP",
                    subject_symbol="AAPL",
                    requested_at=now,
                    failure_kind="transport",
                    retryable=True,
                ),
            )
        for mutation in (
            update(BronzeProviderPayload)
            .where(BronzeProviderPayload.id == quote.id)
            .values(raw_data=[]),
            update(BronzePeerSet)
            .where(BronzePeerSet.id == peers.id)
            .values(raw_data=[]),
            delete(BronzePeerSet).where(BronzePeerSet.id == peers.id),
            update(BronzeTtmSnapshot)
            .where(BronzeTtmSnapshot.id == companies["MSFT"].outcome.id)
            .values(raw_data=[{"changed": True}]),
            delete(BronzeTtmSnapshot).where(
                BronzeTtmSnapshot.id == companies["MSFT"].outcome.id
            ),
            update(FinancialTtmSelection)
            .where(FinancialTtmSelection.id == companies["MSFT"].id)
            .values(bronze_snapshot_id=None),
            update(FinancialAcquisition)
            .where(FinancialAcquisition.research_job_id == job_id)
            .values(policy={}),
            update(FinancialAcquisition)
            .where(FinancialAcquisition.research_job_id == job_id)
            .values(peer_set_id=None),
        ):
            with pytest.raises(DBAPIError, match="immutable"):
                async with session.begin_nested():
                    await session.execute(mutation)


async def test_selected_statement_evidence_is_retained_and_cannot_be_mutated(
    get_session, valid_research_job_id
):

    job = await get_session.get(ResearchJob, valid_research_job_id)
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(job.id, job.user_id, FinancialAcquisitionPolicy())
    ids = await _statement_payloads(get_session, job.id)
    selected = await repository.select_statement_history(job.id, job.user_id, ids)
    for mutation in (
        update(BronzeProviderPayload)
        .where(BronzeProviderPayload.id == ids[0])
        .values(raw_data=[{"changed": True}]),
        delete(FinancialPayloadSelectionMember).where(
            FinancialPayloadSelectionMember.selection_id == selected.id
        ),
        delete(BronzeProviderPayload).where(BronzeProviderPayload.id == ids[0]),
    ):
        with pytest.raises(DBAPIError):
            async with get_session.begin_nested():
                await get_session.execute(mutation)
    additional_ids = await _statement_payloads(get_session, job.id)
    with pytest.raises(DBAPIError, match="membership"):
        async with get_session.begin_nested():
            await get_session.execute(
                insert(FinancialPayloadSelectionMember).values(
                    selection_id=selected.id,
                    research_job_id=job.id,
                    payload_id=additional_ids[0],
                )
            )
            await get_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    recovered = await repository.get_for_research_job(job.id, job.user_id)
    assert recovered.statement_history == selected


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("conflicting", [False, True])
async def test_concurrent_selection_reuses_identities_or_rejects_replacements(
    get_session, valid_research_job_id, conflicting
):

    job = await get_session.get(ResearchJob, valid_research_job_id)
    job_id, owner_id = job.id, job.user_id
    first_ids = await _statement_payloads(get_session, job_id)
    second_ids = (
        await _statement_payloads(get_session, job_id) if conflicting else first_ids
    )
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    start = asyncio.Event()

    async def select_history(ids):
        await start.wait()
        async with sessions() as session, session.begin():
            repository = FinancialAcquisitionRepository(session)
            try:
                await repository.pin_policy(
                    job_id, owner_id, FinancialAcquisitionPolicy()
                )
                await repository.request_ttm_companies(
                    job_id, owner_id, ("AAPL", "MSFT")
                )
                return await repository.select_statement_history(job_id, owner_id, ids)
            except ValueError:
                await session.rollback()
                return None

    async with asyncio.TaskGroup() as group:
        first = group.create_task(select_history(first_ids))
        second = group.create_task(select_history(second_ids))
        start.set()
    results = (first.result(), second.result())
    async with sessions() as session:
        recovered = await FinancialAcquisitionRepository(session).get_for_research_job(
            job_id, owner_id
        )
    if conflicting:
        assert results.count(None) == 1
        assert recovered.statement_history in results
    else:
        assert results[0] == results[1] == recovered.statement_history
    assert len({company.id for company in recovered.ttm_companies}) == 2


async def test_all_selection_and_recovery_methods_reject_cross_user_access(
    get_session, valid_research_job_id, other_research_job_id
):
    job = await get_session.get(ResearchJob, valid_research_job_id)
    other_job = await get_session.get(ResearchJob, other_research_job_id)
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(job.id, job.user_id, FinancialAcquisitionPolicy())
    for operation in (
        lambda: repository.get_for_research_job(job.id, other_job.user_id),
        lambda: repository.pin_policy(
            job.id, other_job.user_id, FinancialAcquisitionPolicy()
        ),
        lambda: repository.select_statement_history(job.id, other_job.user_id, (1,)),
        lambda: repository.select_quote(job.id, other_job.user_id, 1),
        lambda: repository.select_peer_set(job.id, other_job.user_id, 1),
        lambda: repository.select_peer_set_failure(
            job.id,
            other_job.user_id,
            PeerSetRequestFailure(
                provider="FMP",
                subject_symbol="AAPL",
                requested_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
                failure_kind="transport",
                retryable=True,
            ),
        ),
        lambda: repository.request_ttm_companies(job.id, other_job.user_id, ("AAPL",)),
        lambda: repository.select_ttm_outcome(job.id, other_job.user_id, "AAPL", 1),
    ):
        with pytest.raises(ValueError, match="this user"):
            await operation()


async def test_terminal_jobs_replay_saved_success_but_cannot_select_new_work(
    get_session, valid_research_job_id
):
    job = await get_session.get(ResearchJob, valid_research_job_id)
    repository = FinancialAcquisitionRepository(get_session)
    policy = FinancialAcquisitionPolicy()
    await repository.pin_policy(job.id, job.user_id, policy)
    ids = await _statement_payloads(get_session, job.id)
    selected = await repository.select_statement_history(job.id, job.user_id, ids)
    job.status = "completed"
    await get_session.flush()
    assert (
        await repository.select_statement_history(job.id, job.user_id, ids) == selected
    )
    recovered = await repository.pin_policy(job.id, job.user_id, policy)
    assert recovered.statement_history == selected
    with pytest.raises(ValueError, match="active"):
        await repository.request_ttm_companies(job.id, job.user_id, ("AAPL",))
    with pytest.raises(ValueError, match="conflict"):
        await repository.pin_policy(
            job.id, job.user_id, FinancialAcquisitionPolicy(max_concurrency=2)
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_exhausted_peer_set_failure_is_durable_and_distinct_from_unfinished(
    get_session, valid_research_job_id
):

    job = await get_session.get(ResearchJob, valid_research_job_id)
    job_id, owner_id = job.id, job.user_id
    repository = FinancialAcquisitionRepository(get_session)
    before = await repository.pin_policy(job_id, owner_id, FinancialAcquisitionPolicy())
    assert before.peer_set is None
    assert before.peer_set_failure is None
    failure = PeerSetRequestFailure(
        provider="FMP",
        subject_symbol="AAPL",
        requested_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
        failure_kind="transport",
        retryable=True,
    )
    saved = await repository.select_peer_set_failure(job_id, owner_id, failure)
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        recovered_repository = FinancialAcquisitionRepository(session)
        recovered = await recovered_repository.get_for_research_job(job_id, owner_id)
        assert recovered.peer_set is None
        assert recovered.peer_set_failure == saved
        assert (
            await recovered_repository.select_peer_set_failure(
                job_id, owner_id, failure
            )
            == saved
        )
        with pytest.raises(ValueError, match="conflict"):
            await recovered_repository.select_peer_set(job_id, owner_id, 1)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_source_lock_refreshes_cached_payload_before_validating_ownership(
    get_session, valid_research_job_id
):

    job = await get_session.get(ResearchJob, valid_research_job_id)
    job_id, owner_id = job.id, job.user_id
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(job_id, owner_id, FinancialAcquisitionPolicy())
    ids = await _statement_payloads(get_session, job_id)
    await get_session.commit()
    cached = await get_session.get(BronzeProviderPayload, ids[0])
    assert cached.symbol == "AAPL"
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        await session.execute(
            update(BronzeProviderPayload)
            .where(BronzeProviderPayload.id == ids[0])
            .values(symbol="MSFT")
        )
    with pytest.raises(ValueError, match="subject"):
        await repository.select_statement_history(job_id, owner_id, ids)


@pytest.mark.parametrize("status", ["success", "unavailable", "request_failed"])
async def test_selected_ttm_outcomes_reject_replacement_foreign_jobs_and_symbol_mismatch(
    get_session, valid_research_job_id, other_research_job_id, status
):

    job = await get_session.get(ResearchJob, valid_research_job_id)
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(
        job.id, job.user_id, FinancialAcquisitionPolicy(max_ttm_companies=2)
    )
    requested = await repository.request_ttm_companies(
        job.id, job.user_id, (" aapl ", "MSFT", "AAPL")
    )
    assert [company.symbol for company in requested] == ["AAPL", "MSFT"]
    assert (
        await repository.request_ttm_companies(job.id, job.user_id, ("MSFT", "AAPL"))
        == requested
    )
    with pytest.raises(ValueError, match="limit"):
        await repository.request_ttm_companies(job.id, job.user_id, ("GOOG",))
    now = datetime(2026, 10, 18, tzinfo=timezone.utc)
    failed = status == "request_failed"
    raw = RawTtmSnapshot(
        provider="FMP",
        dataset="key-metrics-ttm",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        requested_at=now,
        observed_at=now,
        status=status,
        raw_data={"error": "rate limit"}
        if failed
        else ([] if status == "unavailable" else [{"roeTTM": 0.2}]),
        http_status=429 if failed else 200,
        failure_kind="http" if failed else None,
        retryable=True if failed else None,
    )
    source = BronzeTtmSnapshotRepository(get_session)
    foreign = await source.save(other_research_job_id, raw)
    first = await source.save(job.id, raw)
    second = await source.save(job.id, raw)
    with pytest.raises(ValueError, match="owned"):
        await repository.select_ttm_outcome(job.id, job.user_id, "AAPL", foreign.id)
    with pytest.raises(ValueError, match="symbol"):
        await repository.select_ttm_outcome(job.id, job.user_id, "MSFT", first.id)
    with pytest.raises(ValueError, match="request"):
        await repository.select_ttm_outcome(job.id, job.user_id, "GOOG", first.id)
    selected = await repository.select_ttm_outcome(
        job.id, job.user_id, "AAPL", first.id
    )
    assert selected.id == requested[0].id
    assert selected.outcome.status == status
    with pytest.raises(ValueError, match="conflict"):
        await repository.select_ttm_outcome(job.id, job.user_id, "AAPL", second.id)
    assert (
        await repository.select_ttm_outcome(job.id, job.user_id, "AAPL", first.id)
        == selected
    )


async def test_empty_peer_set_is_final_and_foreign_quote_and_peer_evidence_is_rejected(
    get_session, valid_research_job_id, other_research_job_id
):
    job = await get_session.get(ResearchJob, valid_research_job_id)
    repository = FinancialAcquisitionRepository(get_session)
    await repository.pin_policy(job.id, job.user_id, FinancialAcquisitionPolicy())
    now = datetime(2026, 10, 18, tzinfo=timezone.utc)
    raw_peers = RawPeerSetPayload(
        provider="FMP",
        dataset="stock-peers",
        subject_symbol="AAPL",
        request_params={"symbol": "AAPL"},
        observed_at=now,
        raw_data=[],
    )
    peers_source = BronzePeerSetRepository(get_session)
    foreign_peers = await peers_source.save_for_research_job(
        other_research_job_id, raw_peers
    )
    foreign_quote = BronzeProviderPayload(
        research_job_id=other_research_job_id,
        provider="FMP",
        domain="market",
        dataset="quote",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        raw_data=[{"price": 200}],
        observed_at=now,
    )
    get_session.add(foreign_quote)
    await get_session.flush()
    with pytest.raises(ValueError, match="owned"):
        await repository.select_peer_set(job.id, job.user_id, foreign_peers.id)
    with pytest.raises(ValueError, match="owned"):
        await repository.select_quote(job.id, job.user_id, foreign_quote.id)
    empty_peers = await peers_source.save_for_research_job(job.id, raw_peers)
    saved = await repository.select_peer_set(job.id, job.user_id, empty_peers.id)
    recovered = await repository.get_for_research_job(job.id, job.user_id)
    assert recovered.peer_set == saved
    assert recovered.peer_set.raw_data == []
    assert recovered.peer_set_failure is None
    assert (
        await repository.select_peer_set(job.id, job.user_id, empty_peers.id) == saved
    )
    with pytest.raises(ValueError, match="conflict"):
        await repository.select_peer_set(job.id, job.user_id, foreign_peers.id)


@pytest.mark.parametrize(
    "invalid",
    [
        {"annual_observations": 0},
        {"quarterly_request_limit": True},
        {"statements_max_age_seconds": -1},
        {"quote_max_age_seconds": 1},
        {"max_concurrency": 0},
        {"max_provider_retries": -1},
        {"max_requests": 0},
        {"max_ttm_companies": 0},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": True},
    ],
)
def test_policy_rejects_unbounded_or_invalid_acquisition_requirements(invalid):
    with pytest.raises(ValueError):
        FinancialAcquisitionPolicy.model_validate(invalid)
