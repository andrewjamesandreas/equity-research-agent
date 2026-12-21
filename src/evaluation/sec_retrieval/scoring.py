"""Deterministic matching and evidence recovery metrics for ranked SEC chunks."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction

from evaluation.sec_retrieval.contracts import (
    GoldenEvidenceRequirement,
    GoldenEvidenceSpan,
    GoldenQuestion,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    QuestionRanking,
    select_question_evidence,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import SearchMethod
from app.services.documents.regulatory_filings.policies import RetrievedChunk

MATCHING_POLICY_ID = "span_coverage"
MATCHING_POLICY_VERSION = "v1"
RECOVERY_THRESHOLD = Fraction(9, 10)


@dataclass(frozen=True, slots=True)
class SpanMatch:
    """Selected-chunk coverage of one acceptable span, with its chunks and queries."""

    span_index: int
    intersections: tuple[tuple[int, int], ...]
    covered_characters: int
    span_characters: int
    coverage: Fraction
    recovered: bool
    chunk_ids: tuple[str, ...]
    query_ids: tuple[str, ...]
    query_sources: tuple[tuple[str, SearchMethod], ...]


@dataclass(frozen=True, slots=True)
class RequirementResult:
    """Whether one evidence requirement was recovered, and why not."""

    requirement_id: str
    evidence_role: str
    spans: tuple[SpanMatch, ...]
    recovered: bool
    recovery_span_index: int | None
    failure_reason: str | None


@dataclass(frozen=True, slots=True)
class QuestionMetrics:
    """Recall, success, and recovery ranks of one question at one K."""

    question_id: str
    k: int
    evidence_requirement_recall: Fraction
    required_evidence_recall: Fraction
    question_success: bool
    minimum_k_for_complete_recovery: int | None
    first_recovery_reciprocal_rank: Fraction
    requirements: tuple[RequirementResult, ...]


@dataclass(frozen=True, slots=True)
class MacroMetrics:
    """Per-question metrics at one K averaged over every evaluated question."""

    k: int
    evidence_requirement_recall: Fraction
    required_evidence_recall: Fraction
    question_success: Fraction
    first_recovery_reciprocal_rank: Fraction
    evaluated_question_count: int
    requirement_count: int
    span_count: int
    failure_count: int


def _mean(values: list[Fraction]) -> Fraction:
    return sum(values, Fraction()) / len(values) if values else Fraction()


def _matching_intersection(
    span: GoldenEvidenceSpan, chunk: RetrievedChunk
) -> tuple[int, int] | None:
    if (
        span.document_sha256 != chunk.document_sha256
        or span.section_path != chunk.section_path
        or chunk.start_offset < 0
        or chunk.end_offset <= chunk.start_offset
    ):
        return None
    start = max(span.start_offset, chunk.start_offset)
    end = min(span.end_offset, chunk.end_offset)
    return (start, end) if start < end else None


def _merge(intervals: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return tuple(merged)


def _span_match(
    span: GoldenEvidenceSpan,
    span_index: int,
    chunks: tuple[RetrievedChunk, ...],
    query_by_chunk: dict[str, tuple[tuple[str, SearchMethod], ...]],
) -> SpanMatch:
    intersections: list[tuple[int, int]] = []
    chunk_ids: list[str] = []
    query_ids: list[str] = []
    query_sources: list[tuple[str, SearchMethod]] = []
    for chunk in chunks:
        intersection = _matching_intersection(span, chunk)
        if intersection is None:
            continue
        intersections.append(intersection)
        chunk_ids.append(chunk.chunk_id)
        for query_id, search_method in query_by_chunk.get(chunk.chunk_id, ()):
            if query_id not in query_ids:
                query_ids.append(query_id)
            source = (query_id, search_method)
            if source not in query_sources:
                query_sources.append(source)
    merged = _merge(intersections)
    covered = sum(end - start for start, end in merged)
    span_length = span.end_offset - span.start_offset
    coverage = Fraction(covered, span_length)
    return SpanMatch(
        span_index,
        merged,
        covered,
        span_length,
        coverage,
        coverage >= RECOVERY_THRESHOLD,
        tuple(chunk_ids),
        tuple(query_ids),
        tuple(query_sources),
    )


def _failure_reason(
    spans: tuple[GoldenEvidenceSpan, ...],
    selected: tuple[SpanMatch, ...],
    ranking: QuestionRanking,
    k: int,
) -> str:
    if any(match.covered_characters for match in selected):
        return "insufficient_coverage"
    pooled_below_k = tuple(item.chunk for item in ranking.pooled[k:])
    if any(
        _matching_intersection(span, chunk)
        for span in spans
        for chunk in pooled_below_k
    ):
        return "below_k"
    pooled_ids = {item.chunk.chunk_id for item in ranking.pooled}
    if any(
        _matching_intersection(span, chunk)
        for span in spans
        for query in ranking.queries
        for chunk in query.results
        if chunk.chunk_id not in pooled_ids
    ):
        return "lost_in_fusion"
    return "no_matching_chunk"


def validate_k_values(k_values: Sequence[int]) -> None:
    """Raise ValueError unless the cutoffs are a non-empty set of positive integers."""
    if (
        not k_values
        or any(k <= 0 for k in k_values)
        or len(set(k_values)) != len(k_values)
    ):
        raise ValueError("k_values must contain unique positive integers")


def score_question(
    question: GoldenQuestion,
    ranking: QuestionRanking,
    k_values: Sequence[int],
) -> tuple[QuestionMetrics, ...]:
    """Score one question's verified labels against its pooled ranking at each K.

    Returns:
        One result per K, in ``k_values`` order.

    Raises:
        ValueError: If K values are invalid, the ranking belongs to another
            question, or the ranking's chunk IDs are duplicated or disagree.
    """
    validate_k_values(k_values)
    if ranking.question_id != question.question_id:
        raise ValueError("ranking must belong to the scored golden question")
    candidates = _candidates(ranking)
    recovery = _recovery_ranks(question, candidates)
    return tuple(_metrics_at_k(question, candidates, recovery, k) for k in k_values)


def macro_metrics(
    metrics: Iterable[QuestionMetrics], k_values: Sequence[int]
) -> tuple[MacroMetrics, ...]:
    """Average saved per-question results at each K, in ``k_values`` order."""
    validate_k_values(k_values)
    saved = tuple(metrics)
    return tuple(
        _macro_at_k(k, [result for result in saved if result.k == k]) for k in k_values
    )


@dataclass(frozen=True, slots=True)
class _Candidates:
    """A question's pooled chunks and the fixed queries that returned each chunk."""

    ranking: QuestionRanking
    pooled: tuple[RetrievedChunk, ...]
    query_sources: dict[str, tuple[tuple[str, SearchMethod], ...]]


@dataclass(frozen=True, slots=True)
class _RecoveryRanks:
    """The first rank recovering any requirement, and the smallest complete K."""

    first_recovery: int | None
    minimum_k: int | None


def _candidates(ranking: QuestionRanking) -> _Candidates:
    """Index query provenance by chunk ID, rejecting duplicate or conflicting chunks."""
    pooled = tuple(item.chunk for item in ranking.pooled)
    pooled_by_id = {chunk.chunk_id: chunk for chunk in pooled}
    if len(pooled_by_id) != len(pooled):
        raise ValueError("pooled ranking contains duplicate chunk IDs")
    query_sources: dict[str, tuple[tuple[str, SearchMethod], ...]] = {}
    query_chunks: dict[str, RetrievedChunk] = {}
    for query in ranking.queries:
        for chunk in query.results:
            previous = query_chunks.setdefault(chunk.chunk_id, chunk)
            pooled_chunk = pooled_by_id.get(chunk.chunk_id)
            if not _same_chunk(previous, chunk) or (
                pooled_chunk is not None and not _same_chunk(pooled_chunk, chunk)
            ):
                raise ValueError("chunk ID has inconsistent provenance")
            query_sources[chunk.chunk_id] = (
                *query_sources.get(chunk.chunk_id, ()),
                (query.query_id, query.search_method),
            )
    return _Candidates(ranking, pooled, query_sources)


def _same_chunk(first: RetrievedChunk, second: RetrievedChunk) -> bool:
    """Compare two search results for one chunk, ignoring their scores."""
    return first.model_copy(update={"score": second.score}) == second


def _recovery_ranks(
    question: GoldenQuestion, candidates: _Candidates
) -> _RecoveryRanks:
    """Walk the pooled ranking until a requirement and every required one recover."""
    required_ids = {
        requirement.requirement_id
        for requirement in question.evidence_requirements
        if requirement.evidence_role == "required"
    }
    first_recovery: int | None = None
    minimum_k: int | None = None if required_ids else 0
    for rank in range(1, len(candidates.pooled) + 1):
        recovered_ids = _recovered_requirement_ids(
            question, candidates.pooled[:rank], candidates
        )
        if first_recovery is None and recovered_ids:
            first_recovery = rank
        if minimum_k is None and required_ids <= recovered_ids:
            minimum_k = rank
        if first_recovery is not None and minimum_k is not None:
            break
    return _RecoveryRanks(first_recovery, minimum_k)


def _recovered_requirement_ids(
    question: GoldenQuestion,
    chunks: tuple[RetrievedChunk, ...],
    candidates: _Candidates,
) -> set[str]:
    return {
        requirement.requirement_id
        for requirement in question.evidence_requirements
        if any(
            _span_match(span, index, chunks, candidates.query_sources).recovered
            for index, span in enumerate(requirement.acceptable_spans)
        )
    }


def _metrics_at_k(
    question: GoldenQuestion,
    candidates: _Candidates,
    recovery: _RecoveryRanks,
    k: int,
) -> QuestionMetrics:
    """Score the evidence production would select at K."""
    selected = tuple(
        item.chunk for item in select_question_evidence(candidates.ranking, k=k)
    )
    requirements = tuple(
        _requirement_result(requirement, selected, candidates, k)
        for requirement in question.evidence_requirements
    )
    required = [result for result in requirements if result.evidence_role == "required"]
    required_recovered = sum(result.recovered for result in required)
    first_recovery = recovery.first_recovery
    return QuestionMetrics(
        question.question_id,
        k,
        Fraction(sum(result.recovered for result in requirements), len(requirements)),
        Fraction(required_recovered, len(required)) if required else Fraction(1),
        required_recovered == len(required),
        recovery.minimum_k,
        Fraction(1, first_recovery)
        if first_recovery is not None and first_recovery <= k
        else Fraction(),
        requirements,
    )


def _requirement_result(
    requirement: GoldenEvidenceRequirement,
    selected: tuple[RetrievedChunk, ...],
    candidates: _Candidates,
    k: int,
) -> RequirementResult:
    spans = tuple(
        _span_match(span, index, selected, candidates.query_sources)
        for index, span in enumerate(requirement.acceptable_spans)
    )
    recovery_index = next(
        (match.span_index for match in spans if match.recovered), None
    )
    return RequirementResult(
        requirement.requirement_id,
        requirement.evidence_role,
        spans,
        recovery_index is not None,
        recovery_index,
        None
        if recovery_index is not None
        else _failure_reason(
            requirement.acceptable_spans, spans, candidates.ranking, k
        ),
    )


def _macro_at_k(k: int, per_k: list[QuestionMetrics]) -> MacroMetrics:
    requirements = [requirement for r in per_k for requirement in r.requirements]
    return MacroMetrics(
        k,
        _mean([r.evidence_requirement_recall for r in per_k]),
        _mean([r.required_evidence_recall for r in per_k]),
        _mean([Fraction(r.question_success) for r in per_k]),
        _mean([r.first_recovery_reciprocal_rank for r in per_k]),
        len(per_k),
        len(requirements),
        sum(len(requirement.spans) for requirement in requirements),
        sum(not requirement.recovered for requirement in requirements),
    )
