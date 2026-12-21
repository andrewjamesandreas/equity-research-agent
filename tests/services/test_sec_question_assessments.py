"""Strict assessment contracts preserve the agent's completeness judgment."""

import pytest

from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)


@pytest.fixture
def supported_proposal_data():
    return {
        "status": "answered",
        "answer": "Revenue was $10 million in 2024.",
        "findings": [
            {
                "finding_ref": "F1",
                "statement": "2024 revenue was $10 million.",
                "passage_refs": ["P1"],
            }
        ],
        "passages": [
            {"passage_ref": "P1", "evidence_ref": "E1", "span_ids": ["E1-S1"]}
        ],
        "assessment_rationale": "The disclosure answers the pinned question.",
        "missing_information": [],
        "conflicts": [],
        "limitations": [],
    }


def test_answered_assessment_rejects_reported_material_gaps():
    with pytest.raises(ValueError, match="answered"):
        ProposedSpanQuestionAssessment(
            status="answered",
            answer="Revenue was $10 million.",
            findings=(),
            passages=(),
            assessment_rationale="The current year is reported.",
            missing_information=("Prior-year revenue is unavailable.",),
            conflicts=(),
            limitations=(),
        )


@pytest.mark.parametrize(
    "change",
    [
        "duplicate_passage",
        "duplicate_finding",
        "shared_local_id",
        "dangling",
        "duplicate_support",
        "orphan",
        "uncited_finding",
        "uncited_conflict",
    ],
)
def test_proposals_reject_ambiguous_or_incomplete_reference_graphs(
    supported_proposal_data, change
):
    data = supported_proposal_data
    if change == "duplicate_passage":
        data["passages"].append(data["passages"][0])
    elif change == "duplicate_finding":
        data["findings"].append(data["findings"][0])
    elif change == "shared_local_id":
        data["findings"][0]["finding_ref"] = "P1"
    elif change == "dangling":
        data["findings"][0]["passage_refs"] = ["missing"]
    elif change == "duplicate_support":
        data["findings"][0]["passage_refs"] = ["P1", "P1"]
    elif change == "orphan":
        data["passages"].append(
            {"passage_ref": "P2", "evidence_ref": "E1", "span_ids": ["E1-S2"]}
        )
    elif change == "uncited_finding":
        data["findings"][0]["passage_refs"] = []
    else:
        data["conflicts"] = [
            {
                "description": "Different values.",
                "passage_refs": [],
                "resolved": False,
                "explanation": "Periods match.",
            }
        ]
    with pytest.raises(ValueError):
        ProposedSpanQuestionAssessment.model_validate(data)


@pytest.mark.parametrize(
    "status, answer, gaps",
    [
        ("answered", None, []),
        ("partial", None, ["Prior year"]),
        ("partial", "Current year reported", []),
        ("insufficient_evidence", "A meaningful answer", ["Unavailable"]),
        ("conflicting_evidence", None, []),
    ],
)
def test_primary_status_must_match_reported_answer_gaps_and_conflicts(
    supported_proposal_data, status, answer, gaps
):
    data = {
        **supported_proposal_data,
        "status": status,
        "answer": answer,
        "missing_information": gaps,
    }
    with pytest.raises(
        ValueError, match="status|answered|partial|insufficient|conflicting"
    ):
        ProposedSpanQuestionAssessment.model_validate(data)


@pytest.mark.parametrize("status", ["answered", "partial", "insufficient_evidence"])
def test_unresolved_conflict_takes_precedence_over_other_statuses(
    supported_proposal_data, status
):
    data = supported_proposal_data
    data.update(
        status=status,
        answer=None if status == "insufficient_evidence" else data["answer"],
        missing_information=["Prior year"] if status == "partial" else [],
    )
    data["passages"].append(
        {"passage_ref": "P2", "evidence_ref": "E2", "span_ids": ["E2-S1"]}
    )
    data["conflicts"] = [
        {
            "description": "Two current-year revenue values.",
            "passage_refs": ["P1", "P2"],
            "resolved": False,
            "explanation": "The periods and units match; context does not resolve the difference.",
        }
    ]
    with pytest.raises(ValueError, match="conflicting_evidence"):
        ProposedSpanQuestionAssessment.model_validate(data)


@pytest.mark.parametrize(
    "path, field, value",
    [
        ((), "assessment_id", "invented"),
        ((), "question_execution_id", "invented"),
        ((), "requirements", []),
        (("passages", 0), "source_url", "https://invented.test"),
        (("passages", 0), "document_id", 99),
        (("passages", 0), "chunk_content_sha256", "b" * 64),
        (("passages", 0), "exact_excerpt", "Revenue $10"),
        (("passages", 0), "start_offset", 0),
        (("passages", 0), "span_ids", []),
        (("passages", 0), "span_ids", ["   "]),
        ((), "assessment_rationale", ""),
    ],
)
def test_model_cannot_assign_durable_provenance_or_bypass_strict_fields(
    supported_proposal_data, path, field, value
):
    target = supported_proposal_data
    for key in path:
        target = target[key]
    target[field] = value
    with pytest.raises(ValueError):
        ProposedSpanQuestionAssessment.model_validate(supported_proposal_data)
