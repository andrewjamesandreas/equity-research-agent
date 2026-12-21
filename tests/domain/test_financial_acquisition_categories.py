"""Per-category acquisition types reject invalid evidence combinations."""

from datetime import datetime, timezone

import pytest
from pydantic import TypeAdapter, ValidationError

from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory as Category,
    FinancialAcquisitionPolicy,
    RawFinancialAcquisition,
    RawPeerSetAcquisition,
    RawQuoteAcquisition,
)
from app.services.research_jobs.financial_evidence.acquisition_sync import (
    CATEGORY_RULES,
)

RAW = TypeAdapter(RawFinancialAcquisition)
OBSERVED = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
QUOTE = {
    "provider": "FMP",
    "domain": "market",
    "dataset": "quote",
    "raw_data": [{"symbol": "AAPL", "price": 100}],
}
PEER_SET = {
    "provider": "FMP",
    "dataset": "stock-peers",
    "subject_symbol": "AAPL",
    "request_params": {"symbol": "AAPL"},
    "observed_at": OBSERVED,
    "raw_data": [{"symbol": "MSFT"}],
}
TTM = {
    "provider": "FMP",
    "dataset": "key-metrics-ttm",
    "symbol": "AAPL",
    "request_params": {"symbol": "AAPL"},
    "requested_at": OBSERVED,
    "observed_at": OBSERVED,
    "status": "available",
    "raw_data": [{"symbol": "AAPL", "roeTTM": 0.2}],
}
PEER_FAILURE = {
    "provider": "FMP",
    "subject_symbol": "AAPL",
    "requested_at": OBSERVED,
    "failure_kind": "transport",
    "retryable": True,
}


def test_category_tag_selects_the_matching_acquisition_type():
    quote = RAW.validate_python({"category": "quote", "payload": QUOTE})
    peers = RAW.validate_python({"category": "peer_set", "peer_set": PEER_SET})

    assert isinstance(quote, RawQuoteAcquisition)
    assert isinstance(peers, RawPeerSetAcquisition)


@pytest.mark.parametrize(
    "evidence",
    [
        {"category": "quote", "payload": QUOTE, "ttm": TTM},
        {"category": "quote", "payloads": [QUOTE, QUOTE]},
        {"category": "peer_set", "peer_set": PEER_SET, "payloads": [QUOTE]},
        {"category": "peer_set"},
        {
            "category": "peer_set",
            "peer_set": PEER_SET,
            "peer_set_failure": PEER_FAILURE,
        },
        {"category": "ttm", "payloads": [QUOTE]},
        {"category": "statement_history", "peer_set": PEER_SET},
    ],
    ids=[
        "quote-with-ttm",
        "quote-with-two-payloads",
        "peer-set-with-payloads",
        "peer-set-without-outcome",
        "peer-set-with-response-and-failure",
        "ttm-without-snapshot",
        "statements-with-peer-set",
    ],
)
def test_invalid_category_evidence_fails_validation(evidence):
    with pytest.raises(ValidationError):
        RAW.validate_python(evidence)


def test_category_rules_cover_every_category_with_current_reuse_policy():
    policy = FinancialAcquisitionPolicy()

    rules = {
        category: (
            rule.subject_only,
            rule.reusable,
            rule.max_age_seconds(policy),
        )
        for category, rule in CATEGORY_RULES.items()
    }

    assert rules == {
        Category.STATEMENTS: (True, True, 86400),
        Category.QUOTE: (True, False, 0),
        Category.PEERS: (True, True, 604800),
        Category.TTM: (False, True, 3600),
    }
