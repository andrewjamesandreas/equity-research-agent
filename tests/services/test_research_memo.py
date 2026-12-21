"""Memo contracts preserve prose, rank the backlog and reject writer metadata."""

import pytest

from app.services.research_jobs.research_memo.output import (
    Assumption,
    RankedResearchBacklogItem,
    ResearchMemoOutput,
)


def test_natural_memo_and_assumptions_validate_without_claim_identifiers():
    memo = ResearchMemoOutput.model_validate(
        {
            "research_memo": "# Business\n\nServices drive recurring revenue.\n",
            "assumptions": [
                {
                    "premise": "Retention remains stable.",
                    "basis": "Recent filings describe recurring revenue.",
                    "uncertainty": "Customer cohorts are not disclosed.",
                    "implications": "Recurring revenue may sustain margins.",
                }
            ],
            "ranked_research_backlog": [],
        }
    )
    assert memo.research_memo == "# Business\n\nServices drive recurring revenue.\n"
    assert memo.assumptions[0].premise == "Retention remains stable."
    assert memo.ranked_research_backlog == []


def test_backlog_is_sorted_by_impact_then_uncertainty_with_stable_ties():
    pairs = [
        ("Small gap", "low", "high"),
        ("Major known risk", "high", "low"),
        ("First major unknown", "high", "high"),
        ("Medium gap", "medium", "high"),
        ("Second major unknown", "high", "high"),
    ]
    memo = ResearchMemoOutput.model_validate(
        {
            "research_memo": "# Business\nEvidence remains incomplete.",
            "assumptions": [],
            "ranked_research_backlog": [
                {
                    "question": question,
                    "impact": impact,
                    "uncertainty": uncertainty,
                    "rationale": "The gap could affect business durability.",
                    "evidence_needed": "Customer renewal cohorts.",
                    "possible_implications": "Weak retention would lower confidence.",
                }
                for question, impact, uncertainty in pairs
            ],
        }
    )
    assert [item.question for item in memo.ranked_research_backlog] == [
        "First major unknown",
        "Second major unknown",
        "Major known risk",
        "Medium gap",
        "Small gap",
    ]


@pytest.mark.parametrize("field", ["premise", "basis", "uncertainty", "implications"])
@pytest.mark.parametrize("value", [None, " \n\t"])
def test_present_assumptions_require_four_nonblank_explanations(field, value):
    data = {
        "premise": "Retention remains stable.",
        "basis": "Recent recurring revenue disclosure.",
        "uncertainty": "Cohorts are unavailable.",
        "implications": "Margins may persist.",
    }
    data[field] = value
    with pytest.raises(ValueError, match=field):
        Assumption.model_validate(data)


@pytest.mark.parametrize("value", [None, " \n\t"])
def test_memo_requires_nonblank_prose(value):
    with pytest.raises(ValueError, match="research_memo"):
        ResearchMemoOutput.model_validate(
            {"research_memo": value, "assumptions": [], "ranked_research_backlog": []}
        )


@pytest.fixture
def backlog_data():
    return {
        "question": "Will customer renewal rates persist?",
        "impact": "high",
        "uncertainty": "medium",
        "rationale": "Retention affects revenue durability.",
        "evidence_needed": "Renewal cohorts over several years.",
        "possible_implications": "Weak renewal could undermine recurring margins.",
    }


@pytest.mark.parametrize("field", ["impact", "uncertainty"])
@pytest.mark.parametrize("value", ["med", 1, None])
def test_ratings_use_only_low_medium_high(backlog_data, field, value):
    backlog_data[field] = value
    with pytest.raises(ValueError, match=field):
        RankedResearchBacklogItem.model_validate(backlog_data)


@pytest.mark.parametrize(
    "field", ["question", "rationale", "evidence_needed", "possible_implications"]
)
def test_backlog_requires_nonblank_natural_language_fields(backlog_data, field):
    backlog_data[field] = " \n"
    with pytest.raises(ValueError, match=field):
        RankedResearchBacklogItem.model_validate(backlog_data)


@pytest.mark.parametrize(
    "field", ["passage_citations", "source_url", "assessment_id", "claim_id"]
)
def test_output_rejects_writer_authored_reference_metadata(field):
    with pytest.raises(ValueError, match=field):
        ResearchMemoOutput.model_validate(
            {
                "research_memo": "Business evidence is limited.",
                "assumptions": [],
                "ranked_research_backlog": [],
                field: "invented",
            }
        )


def test_backlog_rejects_writer_supplied_integer_rank(backlog_data):
    with pytest.raises(ValueError, match="rank"):
        RankedResearchBacklogItem.model_validate({**backlog_data, "rank": 1})
