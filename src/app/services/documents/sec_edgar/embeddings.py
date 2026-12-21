"""Create policy-defined embeddings for SEC filing chunks."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
import logging
from math import isfinite
from threading import Lock
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.async_cleanup import observe_late_result
from app.services.documents.contracts import EmbeddingAdapter, EmbeddingClaimRenewer
from app.services.documents.regulatory_filings.policies import EmbeddingPolicy
from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingResult
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingClaim,
    RegulatoryFilingChunkEmbeddingRepository,
    StaleEmbeddingClaimError,
)
from database.documents.models import RegulatoryFilingChunkEmbedding
from database.session import commit_after

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


# Transformers loading changes process-wide PyTorch initialisation state.
_MODEL_CONSTRUCTION_LOCK = Lock()

logger = logging.getLogger(__name__)


class SentenceTransformersEmbeddingAdapter:
    """Embed text locally with cached Sentence Transformers models."""

    def __init__(self) -> None:
        """Initialize an empty cache of policy-selected local models."""
        self._models: dict[tuple[str, str, int], SentenceTransformer] = {}
        self._model_lock = Lock()

    async def embed(
        self, texts: Sequence[str], *, policy: EmbeddingPolicy
    ) -> list[list[float]]:
        """Embed ordered text off the event loop and validate every vector.

        Args:
            texts: Text in the order its vectors must be returned.
            policy: Model, normalization, dimension, and batch configuration.

        Returns:
            One finite, policy-dimensioned vector per input text, in the same
            order.

        Raises:
            ValueError: If model output count, dimension, or values violate the
                policy vector contract.
        """
        return await asyncio.to_thread(self._embed_texts, texts, policy)

    def _embed_texts(
        self, texts: Sequence[str], policy: EmbeddingPolicy
    ) -> list[list[float]]:
        """Run the synchronous provider call and validate its vector contract."""
        model = self._model_for(policy)
        if policy.batch_size is not None:
            encoded_vectors = model.encode(
                list(texts),
                batch_size=policy.batch_size,
                normalize_embeddings=policy.normalization,
            )
        else:
            encoded_vectors = model.encode(
                list(texts),
                normalize_embeddings=policy.normalization,
            )
        vectors = encoded_vectors.tolist()
        if len(vectors) != len(texts):
            raise ValueError("Embedding model did not return one vector per text")
        if any(
            len(vector) != policy.embedding_dimension
            or not all(isfinite(value) for value in vector)
            for vector in vectors
        ):
            raise ValueError("Embedding model returned an invalid vector")
        return vectors

    def _model_for(self, policy: EmbeddingPolicy) -> "SentenceTransformer":
        """Return the cached local model for a policy's output representation."""
        key = (policy.model, policy.model_revision, policy.embedding_dimension)
        with self._model_lock:
            model = self._models.get(key)
            if model is None:
                model = self._build_model(policy)
                self._models[key] = model
            return model

    @staticmethod
    def _build_model(policy: EmbeddingPolicy) -> "SentenceTransformer":
        """Load the exact model revision and output dimension named by a policy."""
        # Lock order is adapter cache, then process construction. Both remain
        # off-loop, and the construction guard is released before encoding.
        with _MODEL_CONSTRUCTION_LOCK:
            from sentence_transformers import SentenceTransformer

            return SentenceTransformer(
                policy.model,
                revision=policy.model_revision,
                truncate_dim=policy.embedding_dimension,
            )


@dataclass(frozen=True)
class EmbeddingClaimTiming:
    """Operational lease timing, independent of the saved embedding policy."""

    lease_duration: timedelta = timedelta(minutes=5)
    renewal_interval_seconds: float = 30
    database_timeout_seconds: float = 10
    cleanup_timeout_seconds: float = 10

    def __post_init__(self) -> None:
        durations = (
            self.lease_duration.total_seconds(),
            self.renewal_interval_seconds,
            self.database_timeout_seconds,
            self.cleanup_timeout_seconds,
        )
        if any(not isfinite(value) or value <= 0 for value in durations):
            raise ValueError("Embedding claim timing must be positive and finite")
        if self.renewal_interval_seconds >= self.lease_duration.total_seconds():
            raise ValueError("Renewal interval must be shorter than the lease")


class SecFilingEmbeddingService:
    """Coordinate durable, policy-defined embeddings for filing chunks."""

    def __init__(
        self,
        embedding_repository: RegulatoryFilingChunkEmbeddingRepository,
        policy: EmbeddingPolicy,
        embedding_adapter: EmbeddingAdapter,
        *,
        session: AsyncSession,
        claim_renewer: EmbeddingClaimRenewer,
        claim_timing: EmbeddingClaimTiming = EmbeddingClaimTiming(),
        renewal_wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Initialize the embedding service.

        Args:
            embedding_repository: Persists policy-specific embedding lifecycle
                rows and completed vectors.
            policy: Exact model and vector representation to materialize.
            embedding_adapter: Provider-specific vector generation seam.
            session: The session `embedding_repository` stages in. Claims
                commit before encoding starts, and each outcome commits once
                it is written.
            claim_renewer: Renews current claims in fresh short transactions.
            claim_timing: Validated operational lease and heartbeat durations.
            renewal_wait: Cancellable interval wait; injectable for controlled tests.
        """
        self._embedding_repository = embedding_repository
        self._session = session
        self._policy = policy
        self._embedding_adapter = embedding_adapter
        self._claim_renewer = claim_renewer
        self._claim_timing = claim_timing
        self._renewal_wait = renewal_wait

    async def create_embeddings(
        self, chunks: RegulatoryFilingChunkingResult
    ) -> list[RegulatoryFilingChunkEmbedding]:
        """Embed pending representations from a deterministic chunking result.

        The chunking result identifies the desired work set, rather than
        requiring every supplied chunk to be newly created. Completed rows for
        the exact policy are reused; pending rows are embedded in chunk-result
        order and persisted as a batch.

        Args:
            chunks: Persisted or reusable chunks from one chunking operation.

        Returns:
            Embedding rows completed during this invocation. Returns an empty
            list when no supplied chunk has a pending embedding.

        Raises:
            ValueError: If the model output does not contain exactly one valid
                vector per pending chunk.
        """
        text_by_chunk_id = {
            request.chunk_payload.chunk_id: request.chunk_payload.chunk_content
            for request in chunks.chunks
        }
        if not text_by_chunk_id:
            return []
        for chunk_id in text_by_chunk_id:
            await self._embedding_repository.create_or_reuse(chunk_id, self._policy)
        claims = await self._embedding_repository.claim_batch(
            embedding_policy=self._policy,
            chunk_ids=text_by_chunk_id,
            limit=min(len(text_by_chunk_id), self._batch_limit),
            lease_duration=self._claim_timing.lease_duration,
        )
        # Commit the claims so no transaction stays open while vectors encode.
        await self._session.commit()
        return await self._embed_and_persist(claims)

    async def ensure_embeddings(
        self,
        chunks: RegulatoryFilingChunkingResult,
        *,
        poll_interval_seconds: float = 0.1,
    ) -> bool:
        """Await compatible embeddings, including work leased by another worker."""

        chunk_ids = [request.chunk_payload.chunk_id for request in chunks.chunks]
        if not chunk_ids:
            return True
        existing = await self._embedding_repository.get_multi(
            chunk_ids=chunk_ids, embedding_policy=self._policy
        )
        if len(existing) == len(chunk_ids) and all(
            row.embedding_status == "completed" for row in existing
        ):
            return True
        while True:
            await self.create_embeddings(chunks)
            rows = await self._embedding_repository.get_multi(
                chunk_ids=chunk_ids, embedding_policy=self._policy
            )
            statuses = {row.chunk_id: row.embedding_status for row in rows}
            if len(statuses) == len(chunk_ids) and all(
                status == "completed" for status in statuses.values()
            ):
                return False
            failed = [
                row
                for row in rows
                if row.embedding_status == "failed" and not row.retryable
            ]
            if failed:
                raise RuntimeError(
                    "Embedding failed permanently for chunks: "
                    + ", ".join(row.chunk_id for row in failed)
                )
            await asyncio.sleep(poll_interval_seconds)

    async def _embed_and_persist(
        self, claims: Sequence[RegulatoryFilingChunkEmbeddingClaim]
    ) -> list[RegulatoryFilingChunkEmbedding]:
        """Encode one already-pending batch and durably record its outcome."""
        if not claims:
            return []
        tokens = {claim.chunk_id: claim.claim_token for claim in claims}
        vectors = await self._encode_while_renewing(claims, tokens)
        return await self._persist_or_record_failure(claims, vectors, tokens)

    async def _encode_while_renewing(
        self,
        claims: Sequence[RegulatoryFilingChunkEmbeddingClaim],
        tokens: Mapping[str, UUID],
    ) -> list[list[float]]:
        """Encode claimed text while renewing its claims, then drain both tasks.

        Lost ownership propagates without recording a failure. A model error is
        recorded only if the heartbeat stopped cleanly.
        """
        model_task = asyncio.create_task(
            self._embedding_adapter.embed(
                [claim.chunk_content for claim in claims], policy=self._policy
            )
        )
        stop_renewal = asyncio.Event()
        heartbeat = asyncio.create_task(self._renew_claims(tokens, stop_renewal))
        try:
            await asyncio.wait(
                (model_task, heartbeat), return_when=asyncio.FIRST_COMPLETED
            )
            # Observe ownership loss before considering even an already-ready result.
            if heartbeat.done():
                await heartbeat
            try:
                vectors = model_task.result()
            except Exception as error:
                await self._record_model_failure(heartbeat, stop_renewal, tokens, error)
                raise
            await self._stop_heartbeat(heartbeat, stop_renewal)
            return vectors
        finally:
            stop_renewal.set()
            await self._drain_tasks((model_task, heartbeat))

    async def _record_model_failure(
        self,
        heartbeat: asyncio.Task[None],
        stop: asyncio.Event,
        tokens: Mapping[str, UUID],
        error: Exception,
    ) -> None:
        """Record a model error only if renewal stopped without losing ownership."""
        try:
            await self._stop_heartbeat(heartbeat, stop)
        except Exception:
            logger.exception("Embedding heartbeat cleanup failed after model error")
        else:
            await self._record_failure(tokens, error)

    async def _drain_tasks(self, tasks: tuple[asyncio.Task, ...]) -> None:
        """Cancel unfinished tasks and wait a bounded time for them to finish."""
        # Cancelling to_thread only detaches the await. Its late output has no
        # reference to this persistence path and is deliberately discarded.
        for task in tasks:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(
            tasks, timeout=self._claim_timing.cleanup_timeout_seconds
        )
        for task in done:
            if not task.cancelled():
                task.exception()
        for task in pending:
            logger.error("Embedding task did not drain within its cleanup timeout")
            task.add_done_callback(observe_late_result)

    async def _persist_or_record_failure(
        self,
        claims: Sequence[RegulatoryFilingChunkEmbeddingClaim],
        vectors: list[list[float]],
        tokens: Mapping[str, UUID],
    ) -> list[RegulatoryFilingChunkEmbedding]:
        """Complete the claimed rows, recording any check or write failure."""
        try:
            if len(vectors) != len(claims):
                raise ValueError("Embedding model did not return one vector per chunk")
            vectors_by_chunk_id = {
                claim.chunk_id: vector
                for claim, vector in zip(claims, vectors, strict=True)
            }
            async with (
                asyncio.timeout(self._claim_timing.database_timeout_seconds),
                commit_after(self._session, also_on=(StaleEmbeddingClaimError,)),
            ):
                return await self._embedding_repository.complete_claimed(
                    embedding_policy=self._policy,
                    vectors_by_chunk_id=vectors_by_chunk_id,
                    claim_tokens_by_chunk_id=tokens,
                )
        except Exception as error:
            await self._record_failure(tokens, error)
            raise

    async def _renew_claims(
        self, tokens: Mapping[str, UUID], stop: asyncio.Event
    ) -> None:
        """Keep current ownership while model construction or encoding is pending."""
        while not stop.is_set():
            await self._renewal_wait(self._claim_timing.renewal_interval_seconds)
            if stop.is_set():
                return
            async with asyncio.timeout(self._claim_timing.database_timeout_seconds):
                await self._claim_renewer(
                    embedding_policy=self._policy,
                    claim_tokens_by_chunk_id=tokens,
                    lease_duration=self._claim_timing.lease_duration,
                )

    async def _stop_heartbeat(
        self, heartbeat: asyncio.Task[None], stop: asyncio.Event
    ) -> None:
        """Drain renewal before a terminal write and propagate observed failures."""
        stop.set()
        heartbeat.cancel()
        done, _ = await asyncio.wait(
            (heartbeat,), timeout=self._claim_timing.cleanup_timeout_seconds
        )
        if not done:
            raise TimeoutError("Embedding heartbeat did not stop before publication")
        if not heartbeat.cancelled():
            heartbeat.result()

    async def _record_failure(
        self, tokens: Mapping[str, UUID], error: Exception
    ) -> None:
        """Record only current ownership, preserving the original model/write error."""
        try:
            async with (
                asyncio.timeout(self._claim_timing.database_timeout_seconds),
                commit_after(self._session, also_on=(StaleEmbeddingClaimError,)),
            ):
                await self._embedding_repository.fail_claimed(
                    embedding_policy=self._policy,
                    claim_tokens_by_chunk_id=tokens,
                    error_type=type(error).__name__,
                    error_message=str(error),
                )
        except Exception:
            logger.exception(
                "Could not record embedding failure under its current claim"
            )

    @property
    def _batch_limit(self) -> int:
        """Return the bounded worker batch size for this resolved policy."""
        return self._policy.batch_size or 100


class DatabaseEmbeddingClaimRenewer:
    """Renew a claimed batch using an independent, short-lived database session."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def __call__(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        claim_tokens_by_chunk_id: Mapping[str, UUID],
        lease_duration: timedelta,
    ) -> None:
        """Commit one atomic renewal and close its session before returning."""
        async with self._sessions() as session, session.begin():
            await RegulatoryFilingChunkEmbeddingRepository(session).renew_claimed(
                embedding_policy=embedding_policy,
                claim_tokens_by_chunk_id=claim_tokens_by_chunk_id,
                lease_duration=lease_duration,
            )
