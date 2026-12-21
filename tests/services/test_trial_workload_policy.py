"""Trial admission preserves trusted execution while allowing research edits."""

from dataclasses import replace

import pytest

from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from app.services.research_jobs.sec_evidence.admission import (
    TrialWorkloadLimits,
    TrialWorkloadViolation,
    admit_trial_configuration,
    broad_question,
)


@pytest.fixture(scope="module")
def baseline(sec_retrieval_configuration):
    return sec_retrieval_configuration


def payload(baseline):
    content = baseline.model_dump(mode="json", exclude={"execution_digest"})
    content["execution_settings"]["question_set"].pop("content_digest")
    return content


def admit(content, baseline, limits=TrialWorkloadLimits()):
    return admit_trial_configuration(
        SecRetrievalConfiguration.model_validate(content),
        baseline=baseline,
        limits=limits,
    )


def test_defaults_keep_every_curated_query_and_filter(baseline):
    accepted = admit(payload(baseline), baseline)
    assert (
        accepted.execution_settings.question_set.questions
        == baseline.execution_settings.question_set.questions
    )
    assert dict(accepted.execution_settings.latest_filings.per_form) == {
        "10-K": 1,
        "10-Q": 1,
        "8-K": 1,
    }


def test_edited_default_and_new_question_use_one_broad_query(baseline):
    content = payload(baseline)
    questions = content["execution_settings"]["question_set"]["questions"]
    unchanged = questions[1]
    questions[0]["research_question"] = "How concentrated are customer revenues?"
    questions[:] = [
        questions[0],
        unchanged,
        broad_question(
            "my-question", "How durable are renewal rates?", result_limit=5
        ).model_dump(mode="json"),
    ]
    content["execution_settings"]["latest_filings"]["per_form"]["8-K"] = 3

    accepted = admit(content, baseline)

    first, second, third = accepted.execution_settings.question_set.questions
    assert second == baseline.execution_settings.question_set.questions[1]
    for question in (first, third):
        assert len(question.queries) == 1
        assert question.queries[0].query == question.research_question
        assert question.queries[0].filters.model_dump() == {
            "accession_number": None,
            "form_type": None,
            "filing_section": None,
        }
        assert question.queries[0].keyword_query is None
        assert question.answer_guidance is None
    assert accepted.execution_settings.latest_filings.per_form["8-K"] == 3
    assert accepted.execution_digest != baseline.execution_digest


@pytest.mark.parametrize(
    "override",
    [
        "queries",
        "query_text",
        "result_limit",
        "evidence_k",
        "chunking",
        "embedding",
        "rrf",
        "keyword",
        "no_scope",
        "filing_count",
        "guidance",
        "filters",
    ],
)
def test_full_yaml_cannot_override_trial_execution_policy(baseline, override):
    content = payload(baseline)
    execution = content["execution_settings"]
    question = execution["question_set"]["questions"][0]
    if override == "queries":
        extra = dict(question["queries"][0], query_id="unbounded-extra")
        question["queries"].append(extra)
    elif override == "query_text":
        question["queries"][0]["query"] = "Run an unrelated expensive query"
    elif override == "result_limit":
        question["queries"][0]["result_limit"] = 20
    elif override == "evidence_k":
        execution["evidence_selection"]["k"] = 100000
    elif override == "chunking":
        execution["chunking_policy"].update(
            version="untrusted-v1", max_tokens=10, overlap_tokens=0
        )
    elif override == "embedding":
        execution["embedding_policy"].update(version="untrusted-v1", batch_size=10000)
    elif override == "rrf":
        execution["retrieval_policy"]["rrf_k"] = 20
    elif override == "keyword":
        execution["keyword_policy"]["enabled"] = False
    elif override == "no_scope":
        execution.pop("latest_filings")
    elif override == "filing_count":
        execution["latest_filings"]["per_form"]["8-K"] = 4
    elif override == "guidance":
        question["answer_guidance"] = "Unapproved generation instruction"
    else:
        question["queries"][0]["filters"] = {}
        # Choose a definitely different narrowing rule even if the first default is broad.
        question["queries"][0]["filters"]["form_type"] = "S-1"
    with pytest.raises(TrialWorkloadViolation):
        admit(content, baseline)


def test_edited_question_cannot_smuggle_additional_queries(baseline):
    content = payload(baseline)
    first = content["execution_settings"]["question_set"]["questions"][0]
    first["research_question"] = "A valid edited research question?"
    first["queries"].append(dict(first["queries"][0], query_id="extra-hidden-query"))
    with pytest.raises(TrialWorkloadViolation):
        admit(content, baseline)


@pytest.mark.parametrize("field", ["question", "query", "keyword"])
def test_trial_text_inputs_are_bounded(baseline, field):
    content = payload(baseline)
    question = content["execution_settings"]["question_set"]["questions"][0]
    if field == "question":
        question["research_question"] = "x" * 4001
    elif field == "query":
        question["queries"][0]["query"] = "x" * 4001
    else:
        question["queries"][0]["keyword_query"] = "x" * 4001
    with pytest.raises(TrialWorkloadViolation, match="text exceeds"):
        admit(content, baseline)


def test_lower_limits_reject_new_work_without_changing_saved_snapshot(baseline):
    accepted = admit(payload(baseline), baseline)
    saved = accepted.model_dump(mode="json")
    lowered = replace(TrialWorkloadLimits(), max_questions=1)
    with pytest.raises(TrialWorkloadViolation, match="Question count"):
        admit(payload(baseline), baseline, lowered)
    assert SecRetrievalConfiguration.model_validate(saved) == accepted


def test_trial_configuration_identity_tracks_content_and_scope(baseline):
    original = admit(payload(baseline), baseline)
    changed = payload(baseline)
    changed["execution_settings"]["latest_filings"]["per_form"] = {"8-K": 2}
    different = admit(changed, baseline)
    repeated = admit(changed, baseline)
    assert different.configuration_id != original.configuration_id
    assert repeated == different
