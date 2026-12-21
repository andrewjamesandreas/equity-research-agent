"""Score the frozen prompt experiment from retained measurements and verdicts."""

from collections import Counter
from fractions import Fraction

from app.domain.contract_types import canonical_content_digest
from evaluation.sec_extraction.records import CaseMeasurement, CaseReview
from evaluation.sec_extraction.fixtures import (
    ReviewedCase,
)
from evaluation.sec_extraction.numeric_coverage import (
    NUMERIC_COVERAGE_VERSION,
    score_numeric_coverage,
)
from evaluation.sec_extraction.review_verdicts import (
    ComparisonDetail,
)

PROMPT_SCORE_VERSION = "signed-change-score/v2"


def _coverage(case: ReviewedCase, measurement: CaseMeasurement | None) -> dict:
    """Retain the expected counts when numeric coverage is unmeasured."""
    if measurement is not None:
        return score_numeric_coverage(measurement).model_dump(mode="json")
    key = case.numeric_answer_key
    fields = {}
    for field in ("answer", "findings"):
        fields[field] = {}
        for metric in ("source_amounts", "derived_deltas"):
            expectations = getattr(key, metric) if key is not None else ()
            ids = [item.expectation_id for item in expectations if field in item.fields]
            fields[field][metric] = {
                "expected": len(ids),
                "present": None,
                "present_ids": [],
                "missing_ids": None,
            }
    return {
        "case_id": case.case_id,
        "scorer_version": NUMERIC_COVERAGE_VERSION,
        "output_digest": None,
        "key_version": key.version if key else None,
        "key_digest": canonical_content_digest(key) if key else None,
        "status": "unmeasured",
        "fields": fields,
    }


def _comparison_counts(values: list[ComparisonDetail]) -> dict:
    counts = Counter(values)
    return {
        "applicable": len(values) - counts["not_applicable"],
        "correct": counts["correct"],
        "incorrect": counts["incorrect"],
        "missing": counts["missing"],
        "not_applicable": counts["not_applicable"],
    }


def prompt_case_scores(
    case: ReviewedCase, measurement: CaseMeasurement | None, verdict: CaseReview | None
) -> dict:
    """Keep fixed expectations visible even when measurement or review is missing."""
    coverage = _coverage(case, measurement)
    assessment = measurement.assessment if measurement else None
    review = verdict.finding_and_answer if verdict else None
    finding_support = direction = delta = answer = None
    primary = None
    if measurement is not None and assessment is None:
        primary = False
    if verdict is not None and review is not None and assessment is not None:
        findings = review.findings
        support = Counter(item.support for item in findings)
        finding_support = {
            "reviewed": len(findings),
            "supported": support["supported"],
            "contradicted": support["contradicted"],
            "insufficient": support["insufficient"],
        }
        direction = _comparison_counts([item.direction for item in findings])
        delta = _comparison_counts([item.delta for item in findings])
        answer = {
            "coverage": review.answer.coverage,
            "contradicted": sum(
                issue.support == "contradicted" for issue in review.answer.issues
            ),
            "unsupported": sum(
                issue.support == "insufficient" for issue in review.answer.issues
            ),
        }
        primary = (
            assessment.status == case.expected_status
            and all(
                count["present"] == count["expected"]
                for field in coverage["fields"].values()
                for count in field.values()
            )
            and all(verdict.qualifiers_preserved.values())
            and all(verdict.gaps_identified.values())
            and not review.has_errors()
        )
    return {
        "primary_pass": primary,
        "numeric_coverage": coverage,
        "finding_support": finding_support,
        "direction": direction,
        "size": delta,
        "answer": answer,
        "required_qualifiers": len(case.required_qualifiers),
        "required_gaps": len(case.material_gaps),
        "missed_qualifiers": (
            sum(not value for value in verdict.qualifiers_preserved.values())
            if verdict is not None
            else None
        ),
        "missed_gaps": (
            sum(not value for value in verdict.gaps_identified.values())
            if verdict is not None
            else None
        ),
    }


def _ratio(numerator: int, denominator: int) -> Fraction | None:
    return Fraction(numerator, denominator) if denominator else None


def _quality_values(score: dict) -> dict[str, Fraction | int | None]:
    values = {"primary": score["primary_pass"]}
    for name in ("source_amounts", "derived_deltas"):
        counts = [field[name] for field in score["numeric_coverage"]["fields"].values()]
        values[name] = (
            _ratio(
                sum(count["present"] for count in counts),
                sum(count["expected"] for count in counts),
            )
            if all(count["present"] is not None for count in counts)
            else None
        )
    support = score["finding_support"]
    values["finding_support"] = (
        _ratio(support["supported"], support["reviewed"]) if support else None
    )
    for name in ("direction", "size"):
        counts = score[name]
        values[name] = (
            _ratio(counts["correct"], counts["applicable"]) if counts else None
        )
    answer = score["answer"]
    answer_applicable = answer is not None and answer["coverage"] != "not_applicable"
    values["answer_contradictions"] = (
        -answer["contradicted"] if answer_applicable else None
    )
    values["answer_unsupported_claims"] = (
        -answer["unsupported"] if answer_applicable else None
    )
    values["answer_coverage"] = (
        int(answer["coverage"] == "complete") if answer_applicable else None
    )
    return values


def compare_prompt_case_scores(first: dict, second: dict) -> dict[str, str]:
    """Describe paired changes without treating missing observations as passes."""
    left, right = _quality_values(first), _quality_values(second)
    result = {}
    for name, before in left.items():
        after = right[name]
        if name in ("direction", "size") and all(
            score[name] is not None and score[name]["applicable"] == 0
            for score in (first, second)
        ):
            outcome = "not_applicable"
        elif before is None or after is None:
            outcome = "unavailable"
        elif after > before:
            outcome = "improved"
        elif after < before:
            outcome = "regressed"
        else:
            outcome = "tied"
        result[name] = outcome
    return result
