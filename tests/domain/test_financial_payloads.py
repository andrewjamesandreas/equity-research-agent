from app.external_apis.adapters.fmp import FMPDataset
from app.domain.financial_payloads import (
    ProviderIdentity,
    ProviderPayloadDomain,
    RawProviderPayload,
)


def test_provider_payload_uses_canonical_persistable_provider_identity():
    payload = RawProviderPayload(
        provider="FMP",
        domain=ProviderPayloadDomain.FINANCIAL,
        dataset=FMPDataset.INCOME_STATEMENT,
        raw_data=[],
    )

    assert payload.provider is ProviderIdentity.FMP
    assert payload.model_dump(mode="json")["provider"] == "FMP"
