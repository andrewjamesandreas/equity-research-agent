"""The filing library's embedding ports.

Embedding services and their callers depend on these contracts. Embedding
providers and the database claim renewer satisfy them structurally; this
module deliberately imports neither SQLAlchemy nor concrete adapters.
"""

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Protocol
from uuid import UUID

from app.services.documents.regulatory_filings.policies import EmbeddingPolicy


class EmbeddingClaimRenewer(Protocol):
    """Extend exact current embedding claims without sharing a processing session."""

    async def __call__(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        claim_tokens_by_chunk_id: Mapping[str, UUID],
        lease_duration: timedelta,
    ) -> None:
        """Renew every unexpired claim atomically, or raise on lost ownership."""
        ...


class EmbeddingAdapter(Protocol):
    """Provider seam for producing policy-defined text embeddings."""

    async def embed(
        self, texts: Sequence[str], *, policy: EmbeddingPolicy
    ) -> list[list[float]]:
        """Embed ordered text according to a resolved embedding policy."""
