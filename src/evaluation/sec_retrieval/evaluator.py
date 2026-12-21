"""Validate, execute, and persist a pinned SEC retrieval evaluation."""

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.contracts import EmbeddingAdapter, EmbeddingClaimRenewer
from app.services.research_jobs.sec_evidence import retrieval as sec_retrieval
from app.services.research_jobs.sec_evidence.questions import EvidenceQuestion
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.documents import evaluation_models
from evaluation.sec_retrieval import loaders, runs
from evaluation.sec_retrieval.contracts import GoldenQuestion
from evaluation.sec_retrieval.loaders import EvaluationInputs, EvaluationRequest
from evaluation.sec_retrieval.preparation import (
    ChunkingService,
    PreparedRetrievalScenario,
    prepare_retrieval_scenario,
)
from evaluation.sec_retrieval.resolver import (
    PinnedDocumentLookup,
    ResolvedPinnedDocument,
    resolve_pinned_documents,
)
from evaluation.sec_retrieval.retrieval import (
    PreparedChunkSearch,
    retrieve_prepared_questions,
)
from evaluation.sec_retrieval.scoring import (
    QuestionMetrics,
    macro_metrics,
    score_question,
)
from evaluation.sec_retrieval.spans import read_pinned_sources, validate_golden_spans


class EvaluationDependencies(Protocol):
    """Repositories, services, and source reader that one evaluation uses."""

    document_repository: PinnedDocumentLookup
    chunking_service: ChunkingService
    embedding_repository: RegulatoryFilingChunkEmbeddingRepository
    embedding_adapter: EmbeddingAdapter
    claim_renewer: EmbeddingClaimRenewer
    search: PreparedChunkSearch

    async def read_source(self, object_key: str) -> bytes: ...


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """Identity, status, and scores of a durable run."""

    run_id: UUID
    status: str
    aggregate_metrics: list[dict[str, Any]] | None
    error_detail: str | None


async def run_evaluation(
    session: AsyncSession,
    dependencies: EvaluationDependencies,
    request: EvaluationRequest,
) -> EvaluationResult:
    """Run or reuse the evaluation a request names and return its terminal run.

    Inputs and golden spans are checked before the run is claimed. A saved run
    with the same identity is returned as is, so a failed run stays failed on
    rerun.

    Raises:
        ValueError: If the request or its inputs are invalid.
    """
    inputs = loaders.load_evaluation_inputs(request)
    resolved = await _resolve_documents_and_verify_spans(inputs, dependencies)
    run = await runs.claim_or_reuse(
        session,
        identity_digest=inputs.identity_digest(),
        inputs=inputs.snapshot(),
        policy_identities=inputs.policy_identities(),
    )
    if run.status == runs.RunStatus.RUNNING:
        run = await _execute_claimed_run(session, run, inputs, resolved, dependencies)
    return EvaluationResult(
        run_id=run.id,
        status=run.status,
        aggregate_metrics=run.aggregate_metrics,
        error_detail=run.error_detail,
    )


async def _execute_claimed_run(
    session: AsyncSession,
    run: evaluation_models.SecRetrievalEvaluationRun,
    inputs: EvaluationInputs,
    resolved: tuple[ResolvedPinnedDocument, ...],
    dependencies: EvaluationDependencies,
) -> evaluation_models.SecRetrievalEvaluationRun:
    """Prepare, retrieve, and score a claimed run, then save its terminal status."""
    run_id = run.id
    golden_ids = [question.question_id for question in inputs.golden.questions]
    try:
        prepared = await prepare_retrieval_scenario(
            inputs.scenario,
            resolved,
            chunking_service=dependencies.chunking_service,
            embedding_repository=dependencies.embedding_repository,
            embedding_adapter=dependencies.embedding_adapter,
            claim_renewer=dependencies.claim_renewer,
            session=session,
        )
        questions = await _record_question_results(
            session, run_id, inputs, prepared, dependencies
        )
        aggregate_metrics = (
            macro_metrics(questions.metrics, inputs.k_values)
            if questions.failed_count == 0
            else None
        )
    except Exception as exc:
        return await runs.fail_unfinished(
            session, run_id, golden_ids, detail=runs.error_detail(exc)
        )
    if aggregate_metrics is None:
        return await runs.fail_unfinished(
            session, run_id, golden_ids, detail=runs.QUESTION_FAILURES_DETAIL
        )
    return await runs.complete(session, run, aggregate_metrics)


async def _resolve_documents_and_verify_spans(
    inputs: EvaluationInputs, dependencies: EvaluationDependencies
) -> tuple[ResolvedPinnedDocument, ...]:
    resolved = await resolve_pinned_documents(
        inputs.documents, dependencies.document_repository
    )
    sources = await read_pinned_sources(resolved, dependencies.read_source)
    validate_golden_spans(inputs.golden, inputs.documents, sources)
    return resolved


@dataclass(frozen=True, slots=True)
class _QuestionResults:
    metrics: tuple[QuestionMetrics, ...]
    failed_count: int


async def _record_question_results(
    session: AsyncSession,
    run_id: UUID,
    inputs: EvaluationInputs,
    prepared: PreparedRetrievalScenario,
    dependencies: EvaluationDependencies,
) -> _QuestionResults:
    golden_by_id = {
        question.question_id: question for question in inputs.golden.questions
    }
    metrics: list[QuestionMetrics] = []
    failed_count = 0
    recorded_count = 0
    for question in inputs.question_set.questions:
        if question.question_id not in golden_by_id:
            continue
        outcome = await _evaluate_question(
            inputs, prepared, question, golden_by_id[question.question_id], dependencies
        )
        await runs.record_question(session, run_id, outcome)
        recorded_count += 1
        if isinstance(outcome, runs.CompletedQuestion):
            metrics.extend(outcome.metrics)
        else:
            failed_count += 1
    if recorded_count != len(inputs.golden.questions):
        raise RuntimeError("Not every golden question reached a terminal result")
    return _QuestionResults(tuple(metrics), failed_count)


async def _evaluate_question(
    inputs: EvaluationInputs,
    prepared: PreparedRetrievalScenario,
    question: EvidenceQuestion,
    label: GoldenQuestion,
    dependencies: EvaluationDependencies,
) -> runs.CompletedQuestion | runs.FailedQuestion:
    ranking = None
    try:
        ranking = (
            await retrieve_prepared_questions(
                prepared,
                inputs.question_set.model_copy(update={"questions": (question,)}),
                search=dependencies.search,
                embedding_adapter=dependencies.embedding_adapter,
            )
        )[0]
        metrics = score_question(label, ranking, inputs.k_values)
        selected = (
            None
            if inputs.selection_k is None
            else sec_retrieval.select_question_evidence(ranking, k=inputs.selection_k)
        )
    except Exception as exc:
        return runs.FailedQuestion(question.question_id, ranking, exc)
    return runs.CompletedQuestion(question.question_id, ranking, metrics, selected)
