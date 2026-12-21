"""Errors raised while interpreting Provider Payloads as Standardized Facts."""

from dataclasses import dataclass


@dataclass(slots=True)
class ProviderPayloadInterpretationError(ValueError):
    """A Provider Payload cannot produce traceable Standardized Facts."""

    provider: str
    domain: str
    dataset: str | None
    reason: str
    provider_payload_id: int | None = None

    def __str__(self) -> str:
        """Return the Provider Payload lineage and interpretation reason."""

        payload_id = (
            f" provider_payload_id={self.provider_payload_id}"
            if self.provider_payload_id is not None
            else ""
        )
        return (
            f"Silver processing failed for provider={self.provider} "
            f"domain={self.domain} dataset={self.dataset}{payload_id}: {self.reason}"
        )
