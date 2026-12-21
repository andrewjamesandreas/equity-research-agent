"""Versioned TTM interpretations used by Financial Analysis Set publication."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.external_apis.adapters.fmp import FMPProvider
from app.domain.financial_payloads import RawTtmSnapshot
from database.crud.financial.provider_ttm_snapshots import BronzeTtmSnapshotRepository
from database.crud.financial.standardized_ttm_snapshots import (
    SilverTtmSnapshotRepository,
)


async def test_catalog_interpretations_round_trip_and_reject_conflicting_definitions(
    get_session, valid_research_job_id, other_research_job_id
):
    sample = Path(__file__).parents[1] / "fixtures/fmp_key_metrics_ttm.json"
    now = datetime.now(timezone.utc)
    payload = RawTtmSnapshot(
        provider="FMP",
        dataset="key-metrics-ttm",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        requested_at=now,
        observed_at=now,
        status="success",
        raw_data=json.loads(sample.read_text()),
        http_status=200,
    )
    bronze = await BronzeTtmSnapshotRepository(get_session).save(
        valid_research_job_id, payload
    )
    (draft,) = FMPProvider.interpret_ttm(bronze)
    repo = SilverTtmSnapshotRepository(get_session)

    saved = await repo.save(valid_research_job_id, draft)
    assert saved.model_dump(exclude={"id", "research_job_id"}) == draft.model_dump()
    assert len(saved.measures) == 42
    assert await repo.save(valid_research_job_id, draft) == saved

    first_measure, *others = draft.measures
    changed = first_measure.model_copy(update={"definition": "different definition"})
    conflict = draft.model_copy(update={"measures": (changed, *others)})
    with pytest.raises(ValueError, match="conflicts with saved evidence"):
        await repo.save(valid_research_job_id, conflict)

    assert await repo.list_for_research_job(valid_research_job_id) == [saved]
    assert await repo.list_for_research_job(other_research_job_id) == []
