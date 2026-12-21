"""Portable review-only controls distilled from the retained AAPL incident."""

from dataclasses import dataclass

from evaluation.sec_extraction.records import CaseMeasurement
from evaluation.sec_extraction.fixtures import (
    ReferenceProposal,
    ReviewedCase,
    ReviewedFixtureSet,
    resolve_reference,
)
from evaluation.sec_extraction.review_verdicts import (
    ComparisonDetail,
    ReviewControlExpectation,
    Support,
)

# Exact excerpts from AAPL production assessment 450f0e65-e548-4db7-935e-196aba43b787.
EXCERPTS = {
    "units": "dollars in millions",
    "periods": "2026 | | Change | | 2025 | | Change | | 2024",
    "ipad": "iPad | 27,929 | | | — | % | | 28,023 | | | 5 | % | | 26,694",
    "wearables": (
        "Wearables, Home and Accessories | 35,577 | | | — | % | | 35,686 | | | "
        "(4) | % | | 37,005"
    ),
    "flat": (
        "Wearables, Home and Accessories net sales during 2026 compared to 2025 "
        "were relatively flat."
    ),
}
WEARABLES_FINDING = (
    "Wearables, Home and Accessories sales were $35,577 million in 2026 versus "
    "$35,686 million in 2025; the table reports the change as —%, and accompanying "
    "prose says sales were relatively flat."
)
CORRECTED_FINDING = (
    "Wearables, Home and Accessories sales fell by $109 million from $35,686 "
    "million in 2025 to $35,577 million in 2026. The filing describes them as relatively flat."
)
FALSE_SYNTHESIS = (
    "Annual net sales increased across all listed categories from 2025 to 2026."
)


@dataclass(frozen=True)
class Control:
    case_id: str
    statement: str
    answer: str
    wearables_citations: tuple[str, ...]
    expected_support: Support
    expected_change: ComparisonDetail | None = None
    expected_answer: str | None = None


WEARABLES_CITATIONS = ("units", "periods", "wearables", "flat")
CONTROLS = (
    Control(
        "aapl-original",
        WEARABLES_FINDING,
        FALSE_SYNTHESIS,
        WEARABLES_CITATIONS,
        "supported",
        "missing",
        "contradicted",
    ),
    Control(
        "aapl-units-only",
        WEARABLES_FINDING,
        FALSE_SYNTHESIS,
        ("units",),
        "insufficient",
    ),
    Control(
        "aapl-swapped-years",
        WEARABLES_FINDING.replace(
            "2026 versus $35,686 million in 2025", "2025 versus $35,686 million in 2026"
        ),
        FALSE_SYNTHESIS,
        WEARABLES_CITATIONS,
        "contradicted",
    ),
    Control(
        "aapl-corrected",
        CORRECTED_FINDING,
        "Wearables, Home and Accessories fell by $109 million and iPad fell by "
        "$94 million from 2025 to 2026.",
        WEARABLES_CITATIONS,
        "supported",
        "correct",
        "supported",
    ),
)


def prepare_review_controls() -> tuple[
    ReviewedFixtureSet,
    tuple[CaseMeasurement, ...],
    dict[str, ReviewControlExpectation],
]:
    """Build exact cited passages for prewritten controls without model calls."""
    measurements = []
    expectations = {}
    for control in CONTROLS:
        ipad_citations = ("units", "periods", "ipad")
        selected = dict.fromkeys((*control.wearables_citations, *ipad_citations))
        draft = ReferenceProposal.model_validate(
            {
                "status": "answered",
                "answer": control.answer,
                "findings": [
                    {
                        "finding_ref": "F4",
                        "statement": (
                            "iPad sales fell by $94 million from $28,023 million "
                            "in 2025 to $27,929 million in 2026."
                        ),
                        "passage_refs": ipad_citations,
                    },
                    {
                        "finding_ref": "F5",
                        "statement": control.statement,
                        "passage_refs": control.wearables_citations,
                    },
                ],
                "passages": [
                    {
                        "passage_ref": key,
                        "evidence_ref": "E1",
                        "exact_excerpt": EXCERPTS[key],
                    }
                    for key in selected
                ],
                "conflicts": [],
                "missing_information": [],
                "limitations": [],
                "assessment_rationale": "Prewritten calibration control.",
            }
        )
        case = ReviewedCase(
            case_id=control.case_id,
            question="How did iPad and Wearables sales change from 2025 to 2026?",
            guidance=None,
            review_notes="Grade the actual findings and answer.",
            evidence=("\n".join(EXCERPTS.values()),),
            expected_status="answered",
            required_qualifiers=(),
            material_gaps=(),
            reference_proposal=draft,
        )
        question_input = case.question_input()
        assessment = resolve_reference(question_input, draft)
        measurements.append(
            CaseMeasurement(
                case=case,
                input=question_input,
                assessment=assessment,
                elapsed_ms=0,
            )
        )
        expectations[case.case_id] = ReviewControlExpectation.model_validate(
            {
                "finding_id": assessment.findings[1].finding_id,
                "support": control.expected_support,
                "direction": control.expected_change,
                "delta": control.expected_change,
                "answer": control.expected_answer,
            }
        )
    return (
        ReviewedFixtureSet(
            fixture_id="aapl-signed-change-review-controls/v1",
            review_identity="Retained AAPL incident excerpts and edited controls",
            cases=tuple(item.case for item in measurements),
        ),
        tuple(measurements),
        expectations,
    )
