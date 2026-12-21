"""Browser research input builds immutable trusted execution snapshots."""

import pytest

from app.services.research_jobs.sec_evidence.admission import (
    CustomResearchInput,
    StaleResearchBaseline,
    TrialWorkloadLimits,
    TrialWorkloadViolation,
    build_custom_configuration,
    research_defaults,
)


def test_builder_preserves_curated_questions_and_rebuilds_edits(
    sec_retrieval_configuration,
):
    baseline = sec_retrieval_configuration
    first, second = baseline.execution_settings.question_set.questions[:2]
    request = CustomResearchInput.model_validate(
        {
            "baseline_version": baseline.execution_digest,
            "questions": [
                {
                    "default_question_id": first.question_id,
                    "text": first.research_question,
                },
                {
                    "default_question_id": second.question_id,
                    "text": "What changed in customer concentration?",
                },
                {"text": "What are the latest material events?"},
            ],
            "filing_counts": {"10-K": 2, "10-Q": 1, "8-K": 3},
        }
    )
    saved = baseline.model_dump(mode="json")
    built = build_custom_configuration(
        request, baseline=baseline, limits=TrialWorkloadLimits()
    )
    unchanged, edited, added = built.execution_settings.question_set.questions
    assert unchanged == first
    for question in (edited, added):
        assert question.category == "Custom research"
        assert question.answer_guidance is None
        assert len(question.queries) == 1
        query = question.queries[0]
        assert query.query == question.research_question
        assert query.question_id == question.question_id
        assert query.keyword_query is None
        assert all(value is None for value in query.filters.model_dump().values())
    assert dict(built.execution_settings.latest_filings.per_form) == {
        "10-K": 2,
        "10-Q": 1,
        "8-K": 3,
    }
    assert built.execution_digest != baseline.execution_digest
    assert baseline.model_dump(mode="json") == saved
    assert (
        research_defaults(baseline, TrialWorkloadLimits()).questions[0].text
        == first.research_question
    )


def test_stale_baseline_is_explicit_and_input_cannot_override_policies(
    sec_retrieval_configuration,
):
    from pydantic import ValidationError

    baseline = sec_retrieval_configuration
    value = {
        "baseline_version": "0" * 64,
        "questions": [{"text": "Is growth durable?"}],
        "filing_counts": {"10-K": 1, "10-Q": 1, "8-K": 1},
    }
    request = CustomResearchInput.model_validate(value)
    with pytest.raises(StaleResearchBaseline):
        build_custom_configuration(
            request, baseline=baseline, limits=TrialWorkloadLimits()
        )
    value["execution_settings"] = {"evidence_selection": {"k": 10000}}
    with pytest.raises(ValidationError):
        CustomResearchInput.model_validate(value)


@pytest.mark.parametrize(
    "change",
    [
        "empty",
        "duplicate",
        "blank",
        "count",
        "boolean",
        "unknown_id",
        "questions",
        "text",
    ],
)
def test_custom_input_rejects_invalid_or_excessive_work(
    sec_retrieval_configuration, change
):
    from pydantic import ValidationError

    baseline = sec_retrieval_configuration
    first = baseline.execution_settings.question_set.questions[0]
    value = {
        "baseline_version": baseline.execution_digest,
        "questions": [
            {"default_question_id": first.question_id, "text": first.research_question}
        ],
        "filing_counts": {"10-K": 1, "10-Q": 1, "8-K": 1},
    }
    if change == "empty":
        value["questions"] = []
    elif change == "duplicate":
        value["questions"] *= 2
    elif change == "blank":
        value["questions"][0]["text"] = "  "
    elif change == "count":
        value["filing_counts"]["8-K"] = 4
    elif change == "boolean":
        value["filing_counts"]["8-K"] = True
    elif change == "unknown_id":
        value["questions"][0]["default_question_id"] = "unknown"
    elif change == "questions":
        value["questions"] = [{"text": "Another question?"}] * 105
    else:
        value["questions"][0]["text"] = "x" * 4001
    with pytest.raises((ValidationError, TrialWorkloadViolation)):
        build_custom_configuration(
            CustomResearchInput.model_validate(value),
            baseline=baseline,
            limits=TrialWorkloadLimits(),
        )
