"""Shared FMP mapping metadata for traceable Silver facts."""

from app.domain.financial_payloads import DurableProviderPayload


def field_lineage(
    payload: DurableProviderPayload,
    source_key: str,
    source_index: int,
) -> dict[str, int | str]:
    """Build field-level mapping metadata for one selected provider row."""

    return {
        "provider_payload_id": payload.id,
        "provider": str(payload.provider),
        "dataset": str(payload.dataset),
        "source_key": source_key,
        "source_index": source_index,
    }
