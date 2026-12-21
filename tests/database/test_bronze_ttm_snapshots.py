"""Bronze TTM evidence is unchanged, company-specific and ResearchJob-scoped."""

from datetime import datetime, timezone

import pytest

from app.domain.financial_payloads import RawTtmSnapshot
from database.crud.financial.provider_ttm_snapshots import BronzeTtmSnapshotRepository


@pytest.mark.asyncio
async def test_repository_retains_full_empty_and_failed_ttm_outcomes(
    get_session, valid_research_job_id, other_research_job_id
):
    repository = BronzeTtmSnapshotRepository(get_session)
    now = datetime(2026, 10, 17, 12, tzinfo=timezone.utc)
    outcomes = [
        dict(
            status="success",
            raw_data=[
                {"symbol": "AAPL", "zero": 0, "nested": {"future": [1, None, -2]}}
            ],
            observed_at=now,
            http_status=200,
        ),
        dict(status="unavailable", raw_data=[], observed_at=now, http_status=200),
        dict(
            status="request_failed",
            raw_data={"error": "not entitled"},
            observed_at=now,
            http_status=403,
            failure_kind="http",
            retryable=False,
        ),
        dict(
            status="request_failed",
            raw_data=None,
            observed_at=None,
            failure_kind="transport",
            retryable=True,
        ),
    ]
    for outcome in outcomes:
        raw = RawTtmSnapshot(
            provider="FMP",
            dataset="key-metrics-ttm",
            symbol="AAPL",
            request_params={"symbol": "AAPL"},
            requested_at=now,
            **outcome,
        )
        saved = await repository.save(valid_research_job_id, raw)
        assert saved.model_dump(exclude={"id", "research_job_id"}) == raw.model_dump()
    # The same company in another ResearchJob must not leak into this read.
    await repository.save(other_research_job_id, raw)
    get_session.expunge_all()
    recovered = await repository.list_for_research_job(valid_research_job_id)
    assert [row.status for row in recovered] == [
        "success",
        "unavailable",
        "request_failed",
        "request_failed",
    ]
    assert recovered[0].raw_data == [
        {"symbol": "AAPL", "zero": 0, "nested": {"future": [1, None, -2]}}
    ]
    assert recovered[1].raw_data == []
    assert recovered[2].http_status == 403
    assert recovered[3].observed_at is None
    assert len(await repository.list_for_research_job(other_research_job_id)) == 1
