"""Resolve the concrete provider module for acquisition or interpretation."""

from httpx import AsyncClient

from app.config.settings import Settings
from app.external_apis.adapters.fmp import FMPProvider
from app.domain.financial_payloads import ProviderIdentity


class UnsupportedProviderError(ValueError):
    """Raised when no concrete provider module exists for an identity."""


class ProviderResolver:
    """Resolve the only concrete provider module currently implemented."""

    @staticmethod
    def _require_supported(identity: ProviderIdentity) -> None:
        """Reject identities without a concrete provider module."""

        valid_providers = [item.value for item in ProviderIdentity]
        if identity not in valid_providers:
            raise UnsupportedProviderError(f"Unsupported provider identity: {identity}")

    @staticmethod
    def for_acquisition(
        identity: ProviderIdentity,
        settings: Settings,
        http_client: AsyncClient,
    ) -> FMPProvider:
        """Build the configured provider with its private acquisition dependencies."""

        ProviderResolver._require_supported(identity)
        return FMPProvider(
            apikey=settings.fmp_api_key.get_secret_value(),
            client=http_client,
        )

    @staticmethod
    def for_payloads(identity: ProviderIdentity) -> FMPProvider:
        """Resolve interpretation solely from durable Provider Payload identity."""

        ProviderResolver._require_supported(identity)
        return FMPProvider()
