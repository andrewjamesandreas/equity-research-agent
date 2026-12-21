"""Preparation of a pinned SEC retrieval scope."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4
from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingResult
from evaluation.sec_retrieval.contracts import (
    RetrievalScenario,
)
from evaluation.sec_retrieval.preparation import (
    ScenarioPreparationError,
    prepare_retrieval_scenario,
)
from evaluation.sec_retrieval.resolver import (
    ResolvedPinnedDocument,
)
from app.services.documents.regulatory_filings import policies
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingClaim,
    RegulatoryFilingChunkEmbeddingRepository,
)


@dataclass
class Row:
    chunk_id: str
    embedding_status: str
    retryable: bool = True


class Embeddings:
    def __init__(self) -> None:
        self.rows: dict[str, Row] = {}
        self.completed = 0

    async def get_multi(self, *, chunk_ids, embedding_policy):
        return [self.rows[key] for key in chunk_ids if key in self.rows]

    async def create_or_reuse(self, chunk_id, embedding_policy):
        return self.rows.setdefault(chunk_id, Row(chunk_id, "pending"))

    async def claim_batch(self, *, embedding_policy, chunk_ids, limit, lease_duration):
        return [
            RegulatoryFilingChunkEmbeddingClaim(
                chunk_id=key,
                chunk_content=key,
                claim_token=uuid4(),
                claim_expires_at=datetime.max.replace(tzinfo=timezone.utc),
            )
            for key in chunk_ids
            if self.rows[key].embedding_status != "completed"
            and self.rows[key].retryable
        ][:limit]

    async def complete_claimed(
        self, *, embedding_policy, vectors_by_chunk_id, claim_tokens_by_chunk_id
    ):
        for key in vectors_by_chunk_id:
            self.rows[key].embedding_status = "completed"
            self.completed += 1
        return [self.rows[key] for key in vectors_by_chunk_id]

    async def fail_claimed(self, **kwargs):
        pass


class Adapter:
    async def embed(self, texts, *, policy):
        return [[0.0] * policy.embedding_dimension for _ in texts]


class Chunker:
    def __init__(self, document: ResolvedPinnedDocument):
        self.document = document
        self.operation_id = uuid4()
        self.calls = 0
        self.policies = []

    async def ensure_chunked(self, document_id, *, chunking_policy):
        self.calls += 1
        self.policies.append(chunking_policy)
        request = policies.RegulatoryFilingCreateRequest.model_construct(
            chunk_payload=policies.ChunkPayload(
                chunk_id=f"chunk-{document_id}", chunk_index=0, chunk_content="text"
            )
        )
        return RegulatoryFilingChunkingResult(
            operation_id=self.operation_id,
            document_id=document_id,
            document_sha256=self.document.document_sha256,
            source_url="https://example.test/document",
            cik=self.document.cik,
            accession_number=self.document.accession_number,
            document_name=self.document.document_name,
            chunking_policy_id=chunking_policy.policy_id,
            chunking_policy_version=chunking_policy.version,
            chunks=(request,),
            reused=self.calls > 1,
        )


def inputs():
    document = ResolvedPinnedDocument(
        document_id=7,
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="report.htm",
        form_type="10-K",
        document_sha256="a" * 64,
        object_key="sec/report.htm",
        object_uri="s3://sec/report.htm",
    )
    scenario = RetrievalScenario.model_validate(
        {
            "scenario_id": "baseline",
            "version": "v1",
            "document_set_id": "pinned",
            "chunking_policy": {
                "policy_id": "sections",
                "version": "v1",
                "strategy": "document",
                "tokenizer": "cl100k_base",
                "max_tokens": 100,
                "overlap_tokens": 10,
            },
            "embedding_policy": {
                "policy_id": "test",
                "version": "v1",
                "model": "test-model",
                "model_revision": "a" * 40,
                "embedding_dimension": 2,
                "normalization": True,
            },
            "query_policy": {"policy_id": "fixed", "version": "v1"},
            "retrieval_policy": {"policy_id": "rrf", "version": "v1", "rrf_k": 60},
        }
    )
    return document, scenario


def test_worker_rejects_retired_parser_releases_and_parses_private_policies_with_the_current_parser():
    from app.services.documents.sec_edgar.filing_parsers import (
        filing_parser_for_policy,
    )

    for version in ("v23", "v26", "v9999"):
        with pytest.raises(
            policies.RetiredSecParserError,
            match=f"does not support SEC parser policy sec_document/{version}",
        ):
            filing_parser_for_policy("sec_document", version)
    assert (
        filing_parser_for_policy("private", "v9999").parser_version
        == policies.CURRENT_SEC_PARSER_RELEASE.parser_id
    )


def test_historical_chunking_policy_loads_from_catalog() -> None:
    policy = policies.resolve_chunking_policy(
        policy_id="sec_document", version="historical-v1"
    )
    assert (policy.max_tokens, policy.overlap_tokens) == (200, 50)


def test_catalog_rejects_changed_settings_under_recovered_identity() -> None:
    chunking = policies.resolve_chunking_policy(policy_id="sec_document", version="v27")
    embedding = policies.resolve_embedding_policy(
        policy_id="sentence_transformers", version="v1"
    )
    with pytest.raises(ValueError, match="historical definition"):
        policies.validate_historical_policy_definitions(
            chunking.model_copy(update={"max_tokens": 300}), embedding
        )


@pytest.mark.parametrize(
    ("version", "query_prefix"),
    [("v2", "Represent this sentence for searching relevant passages: "), ("v3", "")],
)
def test_catalog_preserves_bge_embedding_definitions(
    version: str, query_prefix: str
) -> None:
    policy = policies.resolve_embedding_policy(
        policy_id="sentence_transformers", version=version
    )
    assert policy.model_dump(mode="json") == {
        "policy_id": "sentence_transformers",
        "version": version,
        "model": "BAAI/bge-base-en-v1.5",
        "model_revision": "a5beb1e3e68b9ab74eb54cfd186867f64f240e1a",
        "embedding_dimension": 768,
        "normalization": True,
        "query_prefix": query_prefix,
        "batch_size": 32,
    }


@pytest.mark.asyncio
async def test_prepare_reuses_complete_scope_and_repairs_failed_embedding():
    document, scenario = inputs()
    chunks, embeddings = Chunker(document), Embeddings()

    first = await prepare_retrieval_scenario(
        scenario,
        (document,),
        chunking_service=chunks,
        embedding_repository=cast(RegulatoryFilingChunkEmbeddingRepository, embeddings),
        embedding_adapter=Adapter(),
        claim_renewer=_unexpected_renewal,
        session=AsyncMock(spec=AsyncSession),
    )
    second = await prepare_retrieval_scenario(
        scenario,
        (document,),
        chunking_service=chunks,
        embedding_repository=cast(RegulatoryFilingChunkEmbeddingRepository, embeddings),
        embedding_adapter=Adapter(),
        claim_renewer=_unexpected_renewal,
        session=AsyncMock(spec=AsyncSession),
    )
    assert first == second
    assert first.document_ids == (7,)
    assert first.chunking_operation_ids == (chunks.operation_id,)
    assert embeddings.completed == 1

    embeddings.rows["chunk-7"].embedding_status = "failed"
    await prepare_retrieval_scenario(
        scenario,
        (document,),
        chunking_service=chunks,
        embedding_repository=cast(RegulatoryFilingChunkEmbeddingRepository, embeddings),
        embedding_adapter=Adapter(),
        claim_renewer=_unexpected_renewal,
        session=AsyncMock(spec=AsyncSession),
    )
    assert embeddings.completed == 2


@pytest.mark.asyncio
async def test_prepare_uses_inline_chunking_policy_without_registry():
    document, original_scenario = inputs()
    data = original_scenario.model_dump(mode="json", exclude={"content_digest"})
    data["chunking_policy"] = {
        "policy_id": "sec_document",
        "version": "experiment-v1",
        "strategy": "document",
        "tokenizer": "cl100k_base",
        "max_tokens": 1000,
        "overlap_tokens": 50,
    }
    scenario = RetrievalScenario.model_validate(data)

    chunker = Chunker(document)

    await prepare_retrieval_scenario(
        scenario,
        (document,),
        chunking_service=chunker,
        embedding_repository=cast(
            RegulatoryFilingChunkEmbeddingRepository, Embeddings()
        ),
        embedding_adapter=Adapter(),
        claim_renewer=_unexpected_renewal,
        session=AsyncMock(spec=AsyncSession),
    )

    assert chunker.policies == [
        policies.ChunkingPolicy.model_validate(data["chunking_policy"])
    ]


@pytest.mark.asyncio
async def test_prepare_uses_inline_embedding_policy_without_registry():
    document, original_scenario = inputs()
    data = original_scenario.model_dump(mode="json", exclude={"content_digest"})
    data["embedding_policy"].update(
        embedding_dimension=2,
        normalization=True,
        query_prefix="query: ",
        batch_size=4,
    )
    scenario = RetrievalScenario.model_validate(data)

    prepared = await prepare_retrieval_scenario(
        scenario,
        (document,),
        chunking_service=Chunker(document),
        embedding_repository=cast(
            RegulatoryFilingChunkEmbeddingRepository, Embeddings()
        ),
        embedding_adapter=Adapter(),
        claim_renewer=_unexpected_renewal,
        session=AsyncMock(spec=AsyncSession),
    )

    assert prepared.embedding_policy is scenario.embedding_policy
    assert prepared.embedding_policy.query_prefix == "query: "


@pytest.mark.asyncio
async def test_prepare_rejects_permanently_failed_embedding():
    document, scenario = inputs()
    embeddings = Embeddings()
    embeddings.rows["chunk-7"] = Row("chunk-7", "failed", retryable=False)
    with pytest.raises(ScenarioPreparationError, match="Embeddings incomplete"):
        await prepare_retrieval_scenario(
            scenario,
            (document,),
            chunking_service=Chunker(document),
            embedding_repository=cast(
                RegulatoryFilingChunkEmbeddingRepository, embeddings
            ),
            embedding_adapter=Adapter(),
            claim_renewer=_unexpected_renewal,
            session=AsyncMock(spec=AsyncSession),
        )


async def _unexpected_renewal(**kwargs) -> None:
    """Short existing tests must finish before the default heartbeat interval."""
    raise AssertionError("Unexpected heartbeat in a short embedding test")
