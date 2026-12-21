"""Command-line entry point and production adapters for SEC retrieval evaluation."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

import click

from app.services.documents.contracts import EmbeddingAdapter, EmbeddingClaimRenewer
from app.services.documents.sec_edgar.chunker import RegulatoryFilingChunkingService
from app.services.documents.sec_edgar.embeddings import (
    DatabaseEmbeddingClaimRenewer,
    SentenceTransformersEmbeddingAdapter,
)
from evaluation.sec_retrieval.evaluator import EvaluationResult, run_evaluation
from evaluation.sec_retrieval.loaders import (
    DEFAULT_DOCUMENT_SET_PATH,
    DEFAULT_GOLDEN_SET_PATH,
    EvaluationRequest,
)
from evaluation.sec_retrieval.preparation import ChunkingService
from evaluation.sec_retrieval.resolver import PinnedDocumentLookup
from evaluation.sec_retrieval.retrieval import PreparedChunkSearch
from app.external_apis.adapters.object_storage import (
    ObjectStorage,
    object_storage_from_settings,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.crud.documents.regulatory_filing_chunking_operations import (
    RegulatoryFilingChunkingOperationRepository,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from database.session import async_session_factory


@dataclass
class DatabaseEvaluationDependencies:
    """Production adapters for one CLI invocation."""

    document_repository: PinnedDocumentLookup
    chunking_service: ChunkingService
    embedding_repository: RegulatoryFilingChunkEmbeddingRepository
    embedding_adapter: EmbeddingAdapter
    claim_renewer: EmbeddingClaimRenewer
    search: PreparedChunkSearch
    storage: ObjectStorage

    async def read_source(self, object_key: str) -> bytes:
        return await self.storage.read(object_key)


async def execute(request: EvaluationRequest) -> EvaluationResult:
    """Run an evaluation with production database and storage adapters."""
    async with async_session_factory() as session:
        storage = object_storage_from_settings()
        embeddings = RegulatoryFilingChunkEmbeddingRepository(session)
        dependencies = DatabaseEvaluationDependencies(
            document_repository=SecFilingDocumentRepository(session),
            chunking_service=RegulatoryFilingChunkingService(
                storage,
                RegulatoryFilingChunkingOperationRepository(session),
                session=session,
            ),
            embedding_repository=embeddings,
            embedding_adapter=SentenceTransformersEmbeddingAdapter(),
            claim_renewer=DatabaseEmbeddingClaimRenewer(async_session_factory),
            search=embeddings,
            storage=storage,
        )
        return await run_evaluation(session, dependencies, request)


@click.command()
@click.option(
    "--document-set",
    "document_set_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    default=DEFAULT_DOCUMENT_SET_PATH,
    show_default=True,
)
@click.option(
    "--scenario",
    "scenario_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
)
@click.option(
    "--golden-set",
    "golden_set_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    default=DEFAULT_GOLDEN_SET_PATH,
    show_default=True,
)
@click.option(
    "--question-set",
    "question_set_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
)
@click.option(
    "--configuration",
    "configuration_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="Production champion or private retrieval configuration YAML.",
)
@click.option("--k", "k_values", type=int, multiple=True)
def cli(
    document_set_path: Path,
    scenario_path: Path | None,
    golden_set_path: Path,
    question_set_path: Path | None,
    k_values: tuple[int, ...],
    configuration_path: Path | None,
) -> None:
    """Run a pinned SEC retrieval evaluation against stored filing evidence."""
    request = EvaluationRequest(
        document_set_path=document_set_path,
        golden_set_path=golden_set_path,
        scenario_path=scenario_path,
        question_set_path=question_set_path,
        k_values=k_values or None,
        configuration_path=configuration_path,
    )
    try:
        run = asyncio.run(execute(request))
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"{run.run_id} {run.status}")
    if run.status == "failed":
        raise click.ClickException(run.error_detail or "Evaluation failed")


if __name__ == "__main__":
    cli()
