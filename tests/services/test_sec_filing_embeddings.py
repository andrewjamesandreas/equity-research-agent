"""Unit tests for SEC filing embedding orchestration and vector validation."""

import asyncio
import sys
import threading
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import UUID, uuid4
from unittest.mock import AsyncMock, Mock, call

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingResult
from app.services.documents.sec_edgar.embeddings import (
    EmbeddingAdapter,
    EmbeddingClaimTiming,
    SecFilingEmbeddingService,
    SentenceTransformersEmbeddingAdapter,
)
from app.services.documents.regulatory_filings.policies import EmbeddingPolicy
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingClaim,
    StaleEmbeddingClaimError,
)
from database.documents.models import RegulatoryFilingChunkEmbeddingStatus


POLICY = EmbeddingPolicy(
    policy_id="sentence_transformers",
    version="v1",
    model="test-model",
    model_revision="test-revision",
    embedding_dimension=3,
    normalization=True,
)

DEFAULT_ENCODE_OPTIONS: dict[str, bool] = {"normalize_embeddings": True}


@dataclass
class FakeEmbedding:
    """Minimal embedding lifecycle row used by the service double."""

    chunk_id: str
    embedding_status: RegulatoryFilingChunkEmbeddingStatus | str
    chunk_content: str = ""


class RecordingEmbeddingRepository:
    """Repository double that records service persistence decisions."""

    def __init__(
        self,
        existing: list[FakeEmbedding] | None = None,
        chunk_contents: dict[str, str] | None = None,
    ) -> None:
        self.existing = {
            embedding.chunk_id: embedding for embedding in (existing or [])
        }
        self.get_multi_calls: list[tuple[list[str], EmbeddingPolicy]] = []
        self.create_calls: list[str] = []
        self.update_calls: list[dict[str, list[float]]] = []
        self.failed_calls: list[tuple[list[str], str, str]] = []
        self.claim_calls: list[tuple[list[str] | None, int]] = []
        self.chunk_contents = chunk_contents or {}

    async def get_multi(
        self, *, chunk_ids: dict[str, str], embedding_policy: EmbeddingPolicy
    ) -> list[FakeEmbedding]:
        self.get_multi_calls.append((list(chunk_ids), embedding_policy))
        return [
            self.existing[chunk_id]
            for chunk_id in chunk_ids
            if chunk_id in self.existing
        ]

    async def create_or_reuse(
        self, chunk_id: str, embedding_policy: EmbeddingPolicy
    ) -> FakeEmbedding:
        assert embedding_policy == POLICY
        if chunk_id in self.existing:
            return self.existing[chunk_id]
        self.create_calls.append(chunk_id)
        embedding = FakeEmbedding(
            chunk_id,
            RegulatoryFilingChunkEmbeddingStatus.PENDING,
            self.chunk_contents.get(chunk_id, ""),
        )
        self.existing[chunk_id] = embedding
        return embedding

    async def claim_batch(
        self,
        *,
        embedding_policy: EmbeddingPolicy,
        limit: int,
        lease_duration,
        chunk_ids=None,
    ) -> list[RegulatoryFilingChunkEmbeddingClaim]:
        assert embedding_policy == POLICY
        requested = list(chunk_ids) if chunk_ids is not None else None
        self.claim_calls.append((requested, limit))
        candidates = [
            embedding
            for chunk_id, embedding in self.existing.items()
            if requested is None or chunk_id in requested
            if embedding.embedding_status
            in (
                RegulatoryFilingChunkEmbeddingStatus.PENDING,
                RegulatoryFilingChunkEmbeddingStatus.FAILED,
            )
        ][:limit]
        claims = []
        for embedding in candidates:
            embedding.embedding_status = RegulatoryFilingChunkEmbeddingStatus.RUNNING
            claims.append(
                RegulatoryFilingChunkEmbeddingClaim(
                    chunk_id=embedding.chunk_id,
                    chunk_content=embedding.chunk_content,
                    claim_token=uuid4(),
                    claim_expires_at=datetime.max.replace(tzinfo=timezone.utc),
                )
            )
        return claims

    async def complete_claimed(
        self, *, embedding_policy, vectors_by_chunk_id, claim_tokens_by_chunk_id
    ) -> list[FakeEmbedding]:
        assert embedding_policy == POLICY
        self.update_calls.append(vectors_by_chunk_id)
        completed = []
        for chunk_id in vectors_by_chunk_id:
            embedding = self.existing[chunk_id]
            embedding.embedding_status = RegulatoryFilingChunkEmbeddingStatus.COMPLETED
            completed.append(embedding)
        return completed

    async def fail_claimed(
        self, *, embedding_policy, claim_tokens_by_chunk_id, error_type, error_message
    ) -> list[FakeEmbedding]:
        assert embedding_policy == POLICY
        chunk_ids = list(claim_tokens_by_chunk_id)
        self.failed_calls.append((chunk_ids, error_type, error_message))
        failed = []
        for chunk_id in chunk_ids:
            embedding = self.existing[chunk_id]
            embedding.embedding_status = RegulatoryFilingChunkEmbeddingStatus.FAILED
            failed.append(embedding)
        return failed


class EncodedVectors:
    """Sentence Transformers result double with the production ``tolist`` seam."""

    def __init__(self, vectors: list[list[float]]) -> None:
        self._vectors = vectors

    def tolist(self) -> list[list[float]]:
        """Return vectors in the same shape as NumPy's ``ndarray.tolist``."""
        return self._vectors


class RecordingModel:
    """Sentence Transformer double that records ordered batch input."""

    def __init__(self, vectors: list[list[float]]) -> None:
        self._vectors = vectors
        self.calls: list[tuple[list[str], dict[str, bool | int]]] = []

    def encode(self, texts: list[str], **kwargs: bool | int) -> EncodedVectors:
        """Return configured vectors while recording the requested embedding batch."""
        self.calls.append((texts, kwargs))
        return EncodedVectors(self._vectors)


class FailingModel:
    """Model double that raises during encoding."""

    def encode(self, texts: list[str], **kwargs: bool | int) -> EncodedVectors:
        """Raise the configured embedding error."""
        raise RuntimeError("model unavailable")


class RecordingEmbeddingAdapter:
    """Adapter double that returns configured vectors in the requested order."""

    def __init__(self, vectors: list[list[float]]) -> None:
        self._vectors = vectors
        self.calls: list[tuple[list[str], EmbeddingPolicy]] = []

    async def embed(
        self, texts: list[str], *, policy: EmbeddingPolicy
    ) -> list[list[float]]:
        """Record provider input and return configured vectors."""
        self.calls.append((texts, policy))
        return self._vectors


class FailingEmbeddingAdapter:
    """Adapter double that raises during vector generation."""

    async def embed(
        self, texts: list[str], *, policy: EmbeddingPolicy
    ) -> list[list[float]]:
        """Raise the configured embedding error."""
        raise RuntimeError("model unavailable")


def _chunking_result(
    *chunk_ids_and_text: tuple[str, str],
) -> RegulatoryFilingChunkingResult:
    """Build a minimal chunking result whose payloads satisfy the service contract."""
    chunks = tuple(
        SimpleNamespace(
            chunk_payload=SimpleNamespace(
                chunk_id=chunk_id,
                chunk_content=text,
            )
        )
        for chunk_id, text in chunk_ids_and_text
    )
    return RegulatoryFilingChunkingResult(
        operation_id=UUID("00000000-0000-0000-0000-000000000001"),
        document_id=1,
        document_sha256="a" * 64,
        source_url="https://www.sec.gov/Archives/example.htm",
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="aapl-20241228.htm",
        chunking_policy_id="sec_document",
        chunking_policy_version="v1",
        chunks=chunks,
    )


def _service(
    repository: RecordingEmbeddingRepository,
    adapter: EmbeddingAdapter,
    policy: EmbeddingPolicy = POLICY,
) -> SecFilingEmbeddingService:
    """Build a service with a repository and vector-provider double."""
    return SecFilingEmbeddingService(
        repository,
        policy,
        adapter,
        session=AsyncMock(spec=AsyncSession),
        claim_renewer=_unexpected_renewal,
    )  # type: ignore[arg-type]


def _sentence_transformers_adapter(
    model: RecordingModel | FailingModel,
) -> SentenceTransformersEmbeddingAdapter:
    """Build an adapter whose lazy model loader returns the supplied double."""
    adapter = SentenceTransformersEmbeddingAdapter()
    adapter._build_model = lambda policy: model  # type: ignore[method-assign]
    return adapter


@pytest.mark.parametrize(
    ("texts", "vectors"),
    [
        (["yes"], [[0.1, 0.2, 0.3]]),
        (["yes", "No"], [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]),
    ],
)
@pytest.mark.asyncio
async def test_adapter_preserves_input_cardinality_order_and_dimension(
    texts: list[str], vectors: list[list[float]]
) -> None:
    model = RecordingModel(vectors)
    adapter = _sentence_transformers_adapter(model)

    assert await adapter.embed(texts, policy=POLICY) == vectors
    assert model.calls == [(texts, DEFAULT_ENCODE_OPTIONS)]


@pytest.mark.asyncio
async def test_adapter_passes_a_configured_batch_size() -> None:
    model = RecordingModel([[0.1, 0.2, 0.3]])
    policy = POLICY.model_copy(update={"batch_size": 16})
    adapter = _sentence_transformers_adapter(model)

    assert await adapter.embed(["yes"], policy=policy) == [[0.1, 0.2, 0.3]]
    assert model.calls == [(["yes"], {**DEFAULT_ENCODE_OPTIONS, "batch_size": 16})]


@pytest.mark.parametrize(
    "vectors",
    [
        [[0.1, 0.2]],
        [[0.1, float("nan"), 0.3]],
        [[0.1, float("inf"), 0.3]],
    ],
)
@pytest.mark.asyncio
async def test_adapter_rejects_wrong_dimension_and_nonfinite_vectors(
    vectors: list[list[float]],
) -> None:
    adapter = _sentence_transformers_adapter(RecordingModel(vectors))

    with pytest.raises(ValueError, match="invalid vector"):
        await adapter.embed(["yes"], policy=POLICY)


@pytest.mark.asyncio
async def test_create_embeddings_returns_empty_when_chunking_result_is_empty() -> None:
    repository = RecordingEmbeddingRepository()
    adapter = RecordingEmbeddingAdapter([])

    result = await _service(repository, adapter).create_embeddings(_chunking_result())

    assert result == []
    assert repository.get_multi_calls == []
    assert repository.create_calls == []
    assert repository.update_calls == []
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_create_embeddings_embeds_only_missing_and_pending_rows() -> None:
    repository = RecordingEmbeddingRepository(
        [
            FakeEmbedding("completed", RegulatoryFilingChunkEmbeddingStatus.COMPLETED),
            FakeEmbedding("pending", "pending", "embed this first"),
            FakeEmbedding(
                "failed", RegulatoryFilingChunkEmbeddingStatus.FAILED, "retry this"
            ),
        ],
        chunk_contents={"missing": "embed this second"},
    )
    adapter = RecordingEmbeddingAdapter(
        [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6], [0.7, 0.8, 0.9]]
    )
    chunks = _chunking_result(
        ("completed", "already embedded"),
        ("pending", "embed this first"),
        ("failed", "retry this"),
        ("missing", "embed this second"),
    )

    result = await _service(repository, adapter).create_embeddings(chunks)

    assert [embedding.chunk_id for embedding in result] == [
        "pending",
        "failed",
        "missing",
    ]
    assert repository.get_multi_calls == []
    assert repository.create_calls == ["missing"]
    assert repository.update_calls == [
        {
            "pending": [0.1, 0.2, 0.3],
            "failed": [0.4, 0.5, 0.6],
            "missing": [0.7, 0.8, 0.9],
        }
    ]
    assert adapter.calls == [
        (["embed this first", "retry this", "embed this second"], POLICY)
    ]


@pytest.mark.asyncio
async def test_create_embeddings_rejects_model_output_with_wrong_cardinality() -> None:
    repository = RecordingEmbeddingRepository()
    service = _service(repository, RecordingEmbeddingAdapter([[0.1, 0.2, 0.3]]))

    with pytest.raises(ValueError, match="one vector per chunk"):
        await service.create_embeddings(
            _chunking_result(("one", "first"), ("two", "second"))
        )

    assert repository.update_calls == []


@pytest.mark.asyncio
async def test_create_embeddings_marks_pending_rows_failed_when_model_raises() -> None:
    repository = RecordingEmbeddingRepository()
    service = _service(repository, FailingEmbeddingAdapter())

    with pytest.raises(RuntimeError, match="model unavailable"):
        await service.create_embeddings(
            _chunking_result(("one", "first"), ("two", "second"))
        )

    assert repository.failed_calls == [
        (["one", "two"], "RuntimeError", "model unavailable")
    ]
    assert repository.update_calls == []


@pytest.fixture
def model_constructor(monkeypatch):
    constructor = Mock(
        side_effect=lambda model, *, revision, truncate_dim: RecordingModel(
            [[0.5] * truncate_dim]
        )
    )
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=constructor),
    )
    return constructor


@pytest.mark.parametrize(
    "identity_changes",
    [
        {},
        {"model": "other-model"},
        {"model_revision": "other-revision"},
        {"embedding_dimension": 2},
    ],
)
@pytest.mark.asyncio
async def test_separate_adapters_never_construct_models_concurrently(
    model_constructor, identity_changes: dict[str, str | int]
) -> None:
    loop = asyncio.get_running_loop()
    first_entered = asyncio.Event()
    second_entered = Event()
    second_worker_started = asyncio.Event()
    release_first = Event()

    class StartedAdapter(SentenceTransformersEmbeddingAdapter):
        def _embed_texts(
            self, texts: Sequence[str], policy: EmbeddingPolicy
        ) -> list[list[float]]:
            loop.call_soon_threadsafe(second_worker_started.set)
            return super()._embed_texts(texts, policy)

    def construct(model: str, *, revision: str, truncate_dim: int) -> RecordingModel:
        if model_constructor.call_count == 1:
            loop.call_soon_threadsafe(first_entered.set)
            assert release_first.wait(5), "test did not release first constructor"
        else:
            second_entered.set()
        return RecordingModel([[0.5] * truncate_dim])

    model_constructor.side_effect = construct
    first = asyncio.create_task(
        SentenceTransformersEmbeddingAdapter().embed(["one"], policy=POLICY)
    )
    second = None
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=5)
        second = asyncio.create_task(
            StartedAdapter().embed(
                ["two"], policy=POLICY.model_copy(update=identity_changes)
            )
        )
        await asyncio.wait_for(second_worker_started.wait(), timeout=5)
        # The second executor job has started and delegates to the real adapter.
        # Waiting off-loop also lets unrelated event-loop work progress while the
        # first constructor and the competing model load are blocked.
        overlapped = await asyncio.to_thread(second_entered.wait, 0.2)
    finally:
        release_first.set()
        await asyncio.wait_for(
            asyncio.gather(first, *([second] if second is not None else [])), timeout=5
        )
    assert not overlapped
    assert model_constructor.call_count == 2


@pytest.mark.asyncio
async def test_failed_model_construction_releases_guards_and_leaves_no_cached_model(
    model_constructor,
) -> None:
    model_constructor.side_effect = [
        RuntimeError("checkpoint load failed"),
        RecordingModel([[0.5] * 3]),
        RecordingModel([[0.5] * 3]),
    ]
    adapter = SentenceTransformersEmbeddingAdapter()
    with pytest.raises(RuntimeError, match="checkpoint load failed"):
        await asyncio.wait_for(adapter.embed(["one"], policy=POLICY), timeout=5)

    await asyncio.wait_for(adapter.embed(["one"], policy=POLICY), timeout=5)
    await adapter.embed(["one"], policy=POLICY)
    await asyncio.wait_for(
        SentenceTransformersEmbeddingAdapter().embed(["two"], policy=POLICY), timeout=5
    )

    assert model_constructor.call_count == 3


@pytest.mark.asyncio
async def test_model_construction_guards_do_not_serialize_encoding(
    model_constructor,
) -> None:
    encoding_barrier = Barrier(2, timeout=5)

    def encode(texts, **kwargs):
        encoding_barrier.wait()
        return EncodedVectors([[0.5] * 3])

    model_constructor.side_effect = lambda *args, **kwargs: SimpleNamespace(
        encode=encode
    )
    first = SentenceTransformersEmbeddingAdapter()
    second = SentenceTransformersEmbeddingAdapter()
    # Both encoders must reach the barrier; an encode-wide lock times out.
    await asyncio.wait_for(
        asyncio.gather(
            first.embed(["one"], policy=POLICY), second.embed(["two"], policy=POLICY)
        ),
        timeout=10,
    )


@pytest.mark.asyncio
async def test_adapter_caches_model_revision_and_dimension_independently(
    model_constructor,
) -> None:
    adapter = SentenceTransformersEmbeddingAdapter()
    policies = [
        POLICY,
        POLICY.model_copy(update={"model": "other-model"}),
        POLICY.model_copy(update={"model_revision": "other-revision"}),
        POLICY.model_copy(update={"embedding_dimension": 2}),
    ]
    for policy in policies + [
        POLICY.model_copy(update={"batch_size": 16, "normalization": False})
    ]:
        await adapter.embed(["one"], policy=policy)

    assert model_constructor.call_args_list == [
        call(
            policy.model,
            revision=policy.model_revision,
            truncate_dim=policy.embedding_dimension,
        )
        for policy in policies
    ]


async def _unexpected_renewal(**kwargs) -> None:
    raise AssertionError("Unexpected heartbeat in a short embedding test")


class ControlledRenewal:
    """Advance heartbeat intervals explicitly without wall-clock sleeps."""

    def __init__(self, error=None):
        self.intervals = asyncio.Queue()
        self.renewed = asyncio.Event()
        self.finished = asyncio.Event()
        self.calls = []
        self.error = error
        self.waits = 0

    async def wait(self, seconds):
        self.waits += 1
        await self.intervals.get()

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        try:
            if self.error:
                raise self.error
            self.renewed.set()
        finally:
            self.finished.set()


class ControlledAdapter:
    def __init__(self, error=None):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.error = error

    async def embed(self, texts, *, policy):
        self.started.set()
        try:
            await self.release.wait()
            if self.error:
                raise self.error
            return [[0.1, 0.2, 0.3] for _ in texts]
        finally:
            self.finished.set()


def _renewing_service(repository, adapter, renewal, **kwargs):
    return SecFilingEmbeddingService(
        repository,
        POLICY,
        adapter,
        session=AsyncMock(spec=AsyncSession),
        claim_renewer=renewal,
        renewal_wait=renewal.wait,
        **kwargs,
    )


@asynccontextmanager
async def _embedding_call(renewal, *, adapter=None, repository=None, **kwargs):
    """Own the repeated one-chunk invocation and reap it even when an assertion fails."""
    repository = repository or RecordingEmbeddingRepository()
    adapter = adapter or ControlledAdapter()
    service = _renewing_service(repository, adapter, renewal, **kwargs)
    task = asyncio.create_task(
        service.create_embeddings(_chunking_result(("one", "text")))
    )
    try:
        async with asyncio.timeout(2):
            await adapter.started.wait()
            yield SimpleNamespace(task=task, repository=repository, adapter=adapter)
    finally:
        task.cancel()
        done, _ = await asyncio.wait((task,), timeout=1)
        assert done, "embedding invocation did not drain"
        if not task.cancelled():
            task.exception()


@pytest.mark.parametrize(
    "error",
    [StaleEmbeddingClaimError("owner replaced"), OSError("database unavailable")],
)
async def test_renewal_failure_cancels_model_and_discards_vectors(error):
    renewal = ControlledRenewal(error)
    async with _embedding_call(renewal) as call:
        renewal.intervals.put_nowait(None)
        with pytest.raises(type(error), match=str(error)):
            await call.task
        assert call.adapter.finished.is_set()
        assert call.repository.update_calls == call.repository.failed_calls == []


async def test_renewal_database_timeout_stops_model_and_heartbeat():
    class BlockedRenewal(ControlledRenewal):
        async def __call__(self, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                self.finished.set()

    renewal = BlockedRenewal()
    async with _embedding_call(
        renewal, claim_timing=EmbeddingClaimTiming(database_timeout_seconds=0.01)
    ) as call:
        renewal.intervals.put_nowait(None)
        with pytest.raises(TimeoutError):
            await call.task
        assert renewal.finished.is_set() and call.adapter.finished.is_set()
        assert call.repository.update_calls == call.repository.failed_calls == []


@pytest.mark.parametrize("failure_stage", ["failure_recording", "heartbeat_shutdown"])
async def test_model_error_survives_cleanup_errors(monkeypatch, failure_stage):
    class BrokenCleanup(ControlledRenewal):
        async def __call__(self, **kwargs):
            self.renewed.set()
            try:
                await asyncio.Event().wait()
            finally:
                raise OSError("heartbeat cleanup failed")

    repository = RecordingEmbeddingRepository()
    renewal = (
        BrokenCleanup()
        if failure_stage == "heartbeat_shutdown"
        else ControlledRenewal()
    )
    failure = AsyncMock(side_effect=StaleEmbeddingClaimError("not the owner"))
    if failure_stage == "failure_recording":
        monkeypatch.setattr(repository, "fail_claimed", failure)
    async with _embedding_call(
        renewal,
        repository=repository,
        adapter=ControlledAdapter(RuntimeError("model failed")),
    ) as call:
        renewal.intervals.put_nowait(None)
        await renewal.renewed.wait()
        call.adapter.release.set()
        with pytest.raises(RuntimeError, match="model failed"):
            await call.task
        assert repository.update_calls == repository.failed_calls == []
    if failure_stage == "failure_recording":
        failure.assert_awaited_once()


async def test_cancellation_drains_heartbeat_and_discards_late_thread_output():
    release, finished = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    class ThreadAdapter:
        started = asyncio.Event()

        async def embed(self, texts, *, policy):
            return await asyncio.to_thread(self.encode)

        def encode(self):
            loop.call_soon_threadsafe(self.started.set)
            try:
                assert release.wait(2), "test did not release model thread"
                return [[0.1, 0.2, 0.3]]
            finally:
                finished.set()

    renewal = ControlledRenewal()
    try:
        async with _embedding_call(renewal, adapter=ThreadAdapter()) as call:
            renewal.intervals.put_nowait(None)
            await renewal.renewed.wait()
            call.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call.task
            assert not finished.is_set()
            release.set()
            assert await asyncio.to_thread(finished.wait, 1)
            assert call.repository.update_calls == call.repository.failed_calls == []
    finally:
        release.set()


@pytest.mark.parametrize("empty", [True, False])
async def test_empty_or_fully_reused_work_starts_no_heartbeat(empty):
    repository = RecordingEmbeddingRepository([FakeEmbedding("one", "completed")])
    adapter, renewal = RecordingEmbeddingAdapter([]), ControlledRenewal()
    chunks = _chunking_result() if empty else _chunking_result(("one", "text"))

    await _renewing_service(repository, adapter, renewal).create_embeddings(chunks)

    assert renewal.waits == 0
    assert adapter.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lease_duration": timedelta(0)},
        {"renewal_interval_seconds": 0},
        {"renewal_interval_seconds": 300},
        {"database_timeout_seconds": -1},
        {"cleanup_timeout_seconds": float("nan")},
    ],
)
def test_claim_timing_rejects_invalid_durations(kwargs):
    with pytest.raises(ValueError):
        EmbeddingClaimTiming(**kwargs)


@pytest.mark.parametrize("entrypoint", ["processing", "evaluation"])
async def test_production_and_evaluation_wire_renewal_through_fresh_sessions(
    monkeypatch, entrypoint
):
    from app.services.documents.sec_edgar import processing
    from evaluation.sec_retrieval import run
    from app.services.documents.regulatory_filings.policies import (
        resolve_chunking_policy,
    )

    module = processing if entrypoint == "processing" else run
    sessions = Mock(return_value=AsyncMock())
    renewer = Mock(return_value=AsyncMock())
    monkeypatch.setattr(module, "async_session_factory", sessions)
    monkeypatch.setattr(module, "DatabaseEmbeddingClaimRenewer", renewer)
    monkeypatch.setattr(module, "object_storage_from_settings", lambda: object())
    if entrypoint == "processing":
        job = SimpleNamespace(
            id=uuid4(),
            filing_selection_policy={},
            chunking_policy=resolve_chunking_policy(
                policy_id="sec_document", version="v27"
            ).model_dump(mode="json"),
            embedding_policy=POLICY.model_dump(mode="json"),
        )
        jobs = SimpleNamespace(
            claim_pending_job=AsyncMock(return_value=job), fail=AsyncMock()
        )
        monkeypatch.setattr(
            processing, "SecFilingProcessingJobRepository", lambda session: jobs
        )
        monkeypatch.setattr(
            processing.FilingSelectionPolicy, "model_validate", lambda value: object()
        )
        monkeypatch.setattr(
            processing, "SecEdgarHttpClient", Mock(return_value=AsyncMock())
        )
        workflow = Mock(return_value=SimpleNamespace(process_claimed_job=AsyncMock()))
        monkeypatch.setattr(processing, "SecFilingProcessingService", workflow)
        await processing.run_sec_filing_processing_job(job.id)
        jobs.fail.assert_not_awaited()
        actual = workflow.call_args.kwargs["embedding_service"]._claim_renewer
    else:
        workflow = AsyncMock()
        monkeypatch.setattr(run, "run_evaluation", workflow)
        await run.execute(run.EvaluationRequest())
        actual = workflow.call_args.args[1].claim_renewer
    assert actual is renewer.return_value
    renewer.assert_called_once_with(sessions)


@pytest.mark.parametrize("model_error", [False, True])
async def test_terminal_write_waits_for_inflight_renewal_cleanup(model_error):
    stopping, release_cleanup = asyncio.Event(), asyncio.Event()

    class DrainingRenewal(ControlledRenewal):
        async def __call__(self, **kwargs):
            self.renewed.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopping.set()
                await release_cleanup.wait()
                self.finished.set()

    renewal = DrainingRenewal()
    async with _embedding_call(
        renewal,
        adapter=ControlledAdapter(
            RuntimeError("model failed") if model_error else None
        ),
    ) as call:
        try:
            renewal.intervals.put_nowait(None)
            await renewal.renewed.wait()
            call.adapter.release.set()
            await stopping.wait()
            assert call.repository.update_calls == call.repository.failed_calls == []
            assert not call.task.done()
            release_cleanup.set()
            if model_error:
                with pytest.raises(RuntimeError, match="model failed"):
                    await call.task
                assert call.repository.failed_calls
            else:
                await call.task
                assert call.repository.update_calls
            assert renewal.finished.is_set()
        finally:
            release_cleanup.set()


@pytest.mark.parametrize(
    "cancel", [False, True], ids=["model_returns", "owner_cancelled"]
)
async def test_bounded_cleanup_cannot_restart_heartbeat_after_owner_exits(cancel):
    release = asyncio.Event()

    class DelayedCancellation(ControlledRenewal):
        async def wait(self, seconds):
            await asyncio.sleep(0)

        async def __call__(self, **kwargs):
            self.task = asyncio.current_task()
            self.calls.append(kwargs)
            self.renewed.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
            self.finished.set()

    renewal = DelayedCancellation()
    renewal.task = None
    async with _embedding_call(
        renewal, claim_timing=EmbeddingClaimTiming(cleanup_timeout_seconds=0.01)
    ) as call:
        try:
            await renewal.renewed.wait()
            if cancel:
                call.task.cancel()
            else:
                call.adapter.release.set()
            with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                await call.task
            assert not renewal.finished.is_set()
            assert call.repository.update_calls == call.repository.failed_calls == []
        finally:
            release.set()
            if renewal.task is not None:
                await asyncio.wait_for(renewal.task, 1)
        assert len(renewal.calls) == 1
