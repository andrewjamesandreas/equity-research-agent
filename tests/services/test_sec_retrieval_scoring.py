"""Hand-calculated recovery examples for the public scoring boundary."""

from fractions import Fraction

import pytest

from evaluation.sec_retrieval.contracts import (
    GoldenQuestion,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    EvidenceQueryOutcome,
    PooledChunk,
    QuestionRanking,
    pool_question,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import SearchMethod
from evaluation.sec_retrieval.scoring import (
    macro_metrics,
    score_question,
    validate_k_values,
)
from app.services.documents.regulatory_filings.policies import RetrievedChunk

HASH = "a" * 64
TEXT_HASH = "b" * 64


def span(start=0, end=10, *, section="item_1", document=HASH):
    return dict(
        document_sha256=document,
        section_path=section,
        start_offset=start,
        end_offset=end,
        text_sha256=TEXT_HASH,
    )


def question(requirements):
    return GoldenQuestion.model_validate(
        {"question_id": "q", "evidence_requirements": requirements}
    )


def requirement(identifier, spans, role="required"):
    return dict(requirement_id=identifier, evidence_role=role, acceptable_spans=spans)


def chunk(identifier, start, end, *, section="item_1", document=HASH):
    return RetrievedChunk.model_construct(
        chunk_id=identifier,
        score=1.0,
        start_offset=start,
        end_offset=end,
        section_path=section,
        document_sha256=document,
    )


def ranking(pooled, queries=()):
    return QuestionRanking(
        "q",
        tuple(EvidenceQueryOutcome(name, tuple(items)) for name, items in queries),
        tuple(PooledChunk(item, 1.0) for item in pooled),
    )


def test_containment_and_duplicate_overlap_have_exact_coverage_and_provenance():
    a = chunk("a", 0, 6)
    b = chunk("b", 4, 12)
    first, second = score_question(
        question([requirement("r", [span()])]),
        ranking(
            [a, b],
            [("first", [a]), ("second", [a.model_copy(update={"score": 0.4}), b])],
        ),
        (1, 2),
    )
    macro = macro_metrics((first, second), (1, 2))
    assert first.requirements[0].spans[0].coverage == Fraction(3, 5)
    assert first.requirements[0].failure_reason == "insufficient_coverage"
    match = second.requirements[0].spans[0]
    assert match.intersections == ((0, 10),)
    assert match.covered_characters == 10
    assert match.coverage == 1
    assert match.chunk_ids == ("a", "b")
    assert match.query_ids == ("first", "second")
    assert second.minimum_k_for_complete_recovery == 2
    assert second.first_recovery_reciprocal_rank == Fraction(1, 2)
    assert second.question_success
    assert macro[0].failure_count == 1
    assert macro[1].requirement_count == 1
    assert macro[1].span_count == 1


def test_adjacent_intersections_and_alternative_spans_recover_requirement():
    a = chunk("a", 20, 25)
    b = chunk("b", 25, 29)
    (result,) = score_question(
        question([requirement("r", [span(), span(20, 30)])]),
        ranking([a, b]),
        (2,),
    )
    assert result.requirements[0].spans[0].coverage == 0
    assert result.requirements[0].spans[1].intersections == ((20, 29),)
    assert result.requirements[0].recovery_span_index == 1
    assert result.required_evidence_recall == 1


def test_section_and_document_must_match_and_below_k_is_reported():
    wrong_section = chunk("wrong_section", 0, 10, section="item_2")
    wrong_document = chunk("wrong_document", 0, 10, document="c" * 64)
    good = chunk("good", 0, 10)
    at_one, at_three = score_question(
        question([requirement("r", [span()])]),
        ranking([wrong_section, wrong_document, good]),
        (1, 3),
    )
    assert at_one.requirements[0].failure_reason == "below_k"
    assert at_one.requirements[0].spans[0].coverage == 0
    assert at_one.first_recovery_reciprocal_rank == 0
    assert at_three.question_success
    assert at_three.minimum_k_for_complete_recovery == 3
    assert at_three.first_recovery_reciprocal_rank == Fraction(1, 3)


def test_lost_fusion_and_absent_chunks_have_deterministic_reasons():
    good = chunk("good", 0, 10)
    labels = question([requirement("r", [span()])])
    (lost,) = score_question(labels, ranking([], [("query", [good])]), (1,))
    (absent,) = score_question(labels, ranking([]), (1,))
    assert lost.requirements[0].failure_reason == "lost_in_fusion"
    assert absent.requirements[0].failure_reason == "no_matching_chunk"
    assert lost.minimum_k_for_complete_recovery is None


def test_metrics_distinguish_all_requirements_from_required_evidence():
    good = chunk("good", 0, 10)
    labels = question(
        [
            requirement("required", [span()]),
            requirement("supporting", [span(20, 30)], "supporting"),
        ]
    )
    scored = score_question(labels, ranking([good]), (1,))
    (result,) = scored
    assert result.evidence_requirement_recall == Fraction(1, 2)
    assert result.required_evidence_recall == 1
    assert result.question_success
    assert macro_metrics(scored, (1,))[0].failure_count == 1


def test_no_required_evidence_is_complete_at_zero_chunks():
    labels = question([requirement("context", [span()], "contextual")])
    (result,) = score_question(labels, ranking([]), (1,))
    assert result.question_success
    assert result.minimum_k_for_complete_recovery == 0
    assert result.first_recovery_reciprocal_rank == 0


def test_conflicting_chunk_identity_cannot_claim_query_provenance():
    pooled = chunk("same", 0, 10)
    different = chunk("same", 20, 30)
    with pytest.raises(ValueError, match="inconsistent provenance"):
        score_question(
            question([requirement("r", [span()])]),
            ranking([pooled], [("query", [different])]),
            (1,),
        )


def test_same_fixed_query_can_identify_both_search_methods_in_span_provenance():
    a, b = chunk("a", 0, 10), chunk("b", 0, 10)
    pooled = pool_question(
        "q",
        (
            EvidenceQueryOutcome("fixed", (a, b), search_method=SearchMethod.SEMANTIC),
            EvidenceQueryOutcome("fixed", (b, a), search_method=SearchMethod.KEYWORD),
        ),
    )

    (result,) = score_question(question([requirement("r", [span()])]), pooled, (2,))
    match = result.requirements[0].spans[0]

    assert [item.chunk.chunk_id for item in pooled.pooled] == ["a", "b"]
    assert [item.rrf_score for item in pooled.pooled] == [
        1 / 61 + 1 / 62,
        1 / 61 + 1 / 62,
    ]
    assert match.chunk_ids == ("a", "b")
    assert match.query_ids == ("fixed",)
    assert match.query_sources == (("fixed", "semantic"), ("fixed", "keyword"))


def test_query_outcome_rejects_duplicate_chunk_within_one_search_method():
    repeated = chunk("same", 0, 10)

    with pytest.raises(ValueError, match="duplicate chunk IDs"):
        EvidenceQueryOutcome("fixed", (repeated, repeated), SearchMethod.KEYWORD)


@pytest.mark.parametrize("k_values", [(), (0,), (2, 2)])
def test_k_values_must_be_unique_positive_integers(k_values):
    with pytest.raises(ValueError, match="unique positive integers"):
        validate_k_values(k_values)


def test_a_ranking_for_another_question_cannot_be_scored():
    with pytest.raises(ValueError, match="golden question"):
        score_question(
            question([requirement("r", [span()])]),
            QuestionRanking("other", (), ()),
            (1,),
        )
