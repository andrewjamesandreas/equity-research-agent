"""Exact per-ResearchJob Peer Set evidence through the Bronze repository."""

from datetime import datetime, timezone

import pytest

from app.domain.financial_payloads import ProviderIdentity, RawPeerSetPayload
from database.crud.financial.peer_sets import BronzePeerSetRepository


async def test_peer_responses_with_the_same_subject_are_scoped_to_their_jobs(
    get_session, valid_research_job_id, other_research_job_id
):
    repository = BronzePeerSetRepository(get_session)
    first = RawPeerSetPayload(
        provider=ProviderIdentity.FMP,
        dataset="stock-peers",
        subject_symbol="AAPL",
        request_params={"symbol": "AAPL"},
        observed_at=datetime.now(timezone.utc),
        raw_data=[{"symbol": " msft ", "providerField": {"value": 0}}],
    )
    second = first.model_copy(update={"raw_data": [{"symbol": "GOOGL"}]})

    cases = ((valid_research_job_id, first), (other_research_job_id, second))
    for job_id, payload in cases:
        await repository.save_for_research_job(job_id, payload)

    for job_id, payload in cases:
        saved = await repository.get_for_research_job(job_id)
        assert saved is not None
        assert saved.research_job_id == job_id
        assert saved.raw_data == payload.raw_data


async def test_empty_peer_response_remains_a_durable_success(
    get_session, valid_research_job_id
):
    payload = RawPeerSetPayload(
        provider=ProviderIdentity.FMP,
        dataset="stock-peers",
        subject_symbol="AAPL",
        request_params={"symbol": "AAPL"},
        observed_at=datetime(2026, 10, 17, 10, tzinfo=timezone.utc),
        raw_data=[],
    )
    repository = BronzePeerSetRepository(get_session)
    saved = await repository.save_for_research_job(valid_research_job_id, payload)
    loaded = await repository.get_for_research_job(valid_research_job_id)

    assert saved == loaded
    assert saved.raw_data == []
    assert saved.observed_at == payload.observed_at
    assert saved.subject_symbol == "AAPL"

    replacement = payload.model_copy(
        update={
            "raw_data": [{"symbol": "MSFT"}],
            "observed_at": datetime.now(timezone.utc),
        }
    )
    assert (
        await repository.save_for_research_job(valid_research_job_id, replacement)
        == saved
    )


async def test_different_subject_cannot_be_saved_against_a_job(
    get_session, valid_research_job_id
):
    repository = BronzePeerSetRepository(get_session)
    payload = RawPeerSetPayload(
        provider=ProviderIdentity.FMP,
        dataset="stock-peers",
        subject_symbol="MSFT",
        request_params={"symbol": "MSFT"},
        observed_at=datetime.now(timezone.utc),
        raw_data=[],
    )
    with pytest.raises(ValueError, match="subject"):
        await repository.save_for_research_job(valid_research_job_id, payload)
    assert await repository.get_for_research_job(valid_research_job_id) is None
