"""Provider-neutral errors for processing Bronze Provider Payloads to Silver."""

from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)
from app.domain.standardized_facts import ProviderPayloadInterpretationError


def provider_payload_error(
    payload: DurableProviderPayload | None,
    provider: ProviderIdentity,
    domain: ProviderPayloadDomain,
    dataset: str | None,
    reason: str,
) -> ProviderPayloadInterpretationError:
    """Build an interpretation error with explicit Provider Payload lineage."""

    return ProviderPayloadInterpretationError(
        provider=(str(payload.provider) if payload is not None else str(provider)),
        domain=(str(payload.domain) if payload is not None else str(domain)),
        dataset=(str(payload.dataset) if payload is not None else dataset),
        provider_payload_id=(
            payload.id if payload is not None and isinstance(payload.id, int) else None
        ),
        reason=reason,
    )
