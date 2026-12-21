"""Tests for provider-neutral Provider Payload interpretation errors."""

from app.external_apis.adapters.errors import provider_payload_error
from app.domain.financial_payloads import ProviderIdentity, ProviderPayloadDomain


def test_provider_payload_error_uses_explicit_lineage_without_a_payload() -> None:
    error = provider_payload_error(
        payload=None,
        provider=ProviderIdentity.FMP,
        domain=ProviderPayloadDomain.MARKET,
        dataset=None,
        reason="Expected one complete payload set",
    )

    assert error.provider == "FMP"
    assert error.domain == ProviderPayloadDomain.MARKET
    assert error.dataset is None
    assert error.provider_payload_id is None
    assert error.reason == "Expected one complete payload set"
