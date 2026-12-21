"""Financial acquisition selections shared by publication and memo tests."""

from datetime import datetime, timezone
from functools import partial

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from app.domain.financial_payloads import (
    ProviderIdentity,
    RawPeerSetPayload,
    RawTtmSnapshot,
    TtmAcquisitionStatus,
)
from app.domain.financial_acquisitions import PeerSetRequestFailure
from app.services.research_jobs.financial_evidence.preparation import (
    publish_or_recover_analysis_set,
)
from database.financial.provider_payloads import BronzeProviderPayload
from database.research_jobs.models import ResearchJob
from database.crud.financial.peer_sets import BronzePeerSetRepository
from database.crud.financial.provider_ttm_snapshots import BronzeTtmSnapshotRepository
from database.crud.financial.acquisitions import FinancialAcquisitionRepository

OBSERVED = datetime(2026, 8, 10, tzinfo=timezone.utc)


@pytest.fixture
async def selected(get_session, valid_research_job_id, request):
    scenario = getattr(request, "param", {})
    job = await get_session.get(ResearchJob, valid_research_job_id)
    acquisitions = FinancialAcquisitionRepository(get_session)
    await acquisitions.pin_policy(job.id, job.user_id)
    rows = [
        BronzeProviderPayload(
            research_job_id=job.id,
            provider="FMP",
            domain="financial",
            dataset=dataset,
            symbol="AAPL",
            request_params={"symbol": "AAPL", "period": "quarter", "limit": 12},
            observed_at=OBSERVED,
            raw_data=[
                {
                    "symbol": "AAPL",
                    "date": "2026-06-30",
                    "filingDate": "2026-08-01",
                    "period": "Q2",
                    "fiscalYear": "2026",
                    "reportedCurrency": "USD",
                    "revenue": 100,
                    "netIncome": 20,
                    "operatingIncome": 30,
                    "weightedAverageShsOutDil": 10,
                    "operatingCashFlow": 25,
                    "capitalExpenditure": -5,
                    "freeCashFlow": 20,
                    "totalCurrentAssets": 40,
                    "totalCurrentLiabilities": 20,
                }
            ],
        )
        for dataset in (
            "income-statement",
            "balance-sheet-statement",
            "cash-flow-statement",
        )
    ]
    if annual_cashflows := scenario.get("annual_cashflows"):
        rows.append(
            BronzeProviderPayload(
                research_job_id=job.id,
                provider="FMP",
                domain="financial",
                dataset="cash-flow-statement",
                symbol="AAPL",
                request_params={"symbol": "AAPL", "period": "annual", "limit": 5},
                observed_at=datetime(2026, 11, 4, tzinfo=timezone.utc),
                raw_data=annual_cashflows,
            )
        )
    quote = BronzeProviderPayload(
        research_job_id=job.id,
        provider="FMP",
        domain="market",
        dataset="quote",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        observed_at=OBSERVED,
        raw_data=[{"symbol": "AAPL", "price": 123, "currency": "USD"}],
    )
    get_session.add_all([*rows, quote])
    await get_session.flush()
    await acquisitions.select_statement_history(
        job.id, job.user_id, [row.id for row in rows]
    )
    if not scenario.get("missing_quote"):
        await acquisitions.select_quote(job.id, job.user_id, quote.id)
    members = (
        ()
        if scenario.get("empty_peers") or scenario.get("peer_failure")
        else ("MSFT", "GOOG", "META")
    )
    if scenario.get("peer_failure"):
        await acquisitions.select_peer_set_failure(
            job.id,
            job.user_id,
            PeerSetRequestFailure(
                provider=ProviderIdentity.FMP,
                subject_symbol="AAPL",
                requested_at=OBSERVED,
                failure_kind="transport",
                retryable=True,
            ),
        )
    else:
        peer = await BronzePeerSetRepository(get_session).save_for_research_job(
            job.id,
            RawPeerSetPayload(
                provider=ProviderIdentity.FMP,
                dataset="stock-peers",
                subject_symbol="AAPL",
                request_params={"symbol": "AAPL"},
                observed_at=OBSERVED,
                raw_data=[{"symbol": symbol} for symbol in members],
            ),
        )
        await acquisitions.select_peer_set(job.id, job.user_id, peer.id)
    requested = tuple(
        symbol
        for symbol in ("AAPL", *members)
        if not (scenario.get("missing_peer_ttm") and symbol == "MSFT")
    )
    await acquisitions.request_ttm_companies(job.id, job.user_id, requested)
    for symbol, value in (("AAPL", 0.1), ("MSFT", 0.2), ("GOOG", 0.3), ("META", 0.4)):
        if symbol not in requested:
            continue
        if scenario.get("pending_ttm") and symbol == "MSFT":
            continue
        unavailable = scenario.get("subject_unavailable") and symbol == "AAPL"
        failed = scenario.get("partial_peer_failure") and symbol == "META"
        snapshot = await BronzeTtmSnapshotRepository(get_session).save(
            job.id,
            RawTtmSnapshot(
                provider=ProviderIdentity.FMP,
                dataset="key-metrics-ttm",
                symbol=symbol,
                request_params={"symbol": symbol},
                requested_at=OBSERVED,
                observed_at=None if failed else OBSERVED,
                status=TtmAcquisitionStatus.REQUEST_FAILED
                if failed
                else TtmAcquisitionStatus.UNAVAILABLE
                if unavailable
                else TtmAcquisitionStatus.SUCCESS,
                http_status=None if failed else 200,
                failure_kind="transport" if failed else None,
                retryable=True if failed else None,
                raw_data=None
                if failed
                else []
                if unavailable
                else [{"symbol": symbol, "returnOnEquityTTM": value}],
            ),
        )
        await acquisitions.select_ttm_outcome(job.id, job.user_id, symbol, snapshot.id)
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    return (
        partial(publish_or_recover_analysis_set, sessions),
        job.id,
        job.user_id,
        sessions,
    )
