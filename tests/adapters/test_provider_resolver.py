"""Composition tests for resolving concrete provider modules."""

from typing import cast
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from app.config.settings import Settings
from app.external_apis.adapters.fmp import FMPProvider
from app.external_apis.adapters.resolver import (
    ProviderResolver,
    UnsupportedProviderError,
)
from app.domain.financial_payloads import ProviderIdentity


def test_resolver_supplies_fmp_acquisition_dependencies_from_settings() -> None:
    settings = Settings(fmp_api_key="configured-secret")
    http_client = AsyncMock(spec=AsyncClient)

    provider = ProviderResolver.for_acquisition(
        ProviderIdentity.FMP,
        settings,
        http_client,
    )

    assert type(provider) is FMPProvider
    assert provider.apikey == "configured-secret"
    assert provider.client is http_client


def test_resolver_selects_fmp_interpretation_from_durable_identity() -> None:
    provider = ProviderResolver.for_payloads(ProviderIdentity.FMP)

    assert type(provider) is FMPProvider
    assert provider.apikey is None
    assert provider.client is None


@pytest.mark.parametrize("entrypoint", ["acquisition", "payloads"])
def test_resolver_rejects_unsupported_provider_identities(
    entrypoint: str,
) -> None:
    unsupported = cast(ProviderIdentity, "OTHER")

    with pytest.raises(
        UnsupportedProviderError,
        match="Unsupported provider identity: OTHER",
    ):
        if entrypoint == "acquisition":
            ProviderResolver.for_acquisition(
                unsupported,
                Settings(),
                AsyncMock(spec=AsyncClient),
            )
        else:
            ProviderResolver.for_payloads(unsupported)
