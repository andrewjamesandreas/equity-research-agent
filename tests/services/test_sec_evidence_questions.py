"""Public serialization and validation contract for SEC evidence questions."""

import hashlib

import pytest
from pydantic import ValidationError

from app.services.research_jobs.sec_evidence.questions import QuestionSet


def _question_set() -> dict:
    return {
        "set_id": "fixture-sec-core",
        "version": "v1",
        "questions": [
            {
                "question_id": "business-model",
                "category": "business",
                "research_question": "How does the company earn revenue?",
                "answer_guidance": "Describe material revenue streams.",
                "queries": [
                    {
                        "question_id": "business-model",
                        "query_id": "revenue-streams",
                        "query": "principal sources of revenue",
                        "result_limit": 5,
                        "filters": {"form_type": "10-K"},
                    }
                ],
            }
        ],
    }


def test_question_set_round_trips_with_canonical_content_digest() -> None:
    question_set = QuestionSet.model_validate(_question_set())

    canonical = (
        '{"questions":[{"answer_guidance":"Describe material revenue streams.",'
        '"category":"business","queries":[{"filters":{"accession_number":null,'
        '"filing_section":null,"form_type":"10-K"},"query":"principal sources of revenue",'
        '"query_id":"revenue-streams","question_id":"business-model","result_limit":5}],'
        '"question_id":"business-model","research_question":"How does the company earn revenue?"}],'
        '"set_id":"fixture-sec-core","version":"v1"}'
    )
    assert question_set.content_digest == hashlib.sha256(canonical.encode()).hexdigest()
    assert (
        QuestionSet.model_validate_json(question_set.model_dump_json()) == question_set
    )


def test_fixed_keyword_wording_is_preserved_and_changes_question_set_digest() -> None:
    """Curated wording is part of the pinned fixed query's identity."""
    original = QuestionSet.model_validate(_question_set())
    payload = _question_set()
    payload["questions"][0]["queries"][0]["keyword_query"] = "  net sales  "
    curated = QuestionSet.model_validate(payload)

    assert curated.questions[0].queries[0].keyword_query == "  net sales  "
    assert curated.content_digest != original.content_digest
    assert QuestionSet.model_validate_json(curated.model_dump_json()) == curated
    payload["content_digest"] = original.content_digest
    with pytest.raises(ValidationError, match="content_digest"):
        QuestionSet.model_validate(payload)


@pytest.mark.parametrize("wording", ["", "  ", "\n\t", 42, True])
def test_fixed_keyword_wording_rejects_blank_or_nontext_values(wording: object) -> None:
    """Keyword wording must be nonblank text when supplied."""
    payload = _question_set()
    payload["questions"][0]["queries"][0]["keyword_query"] = wording
    with pytest.raises(ValidationError):
        QuestionSet.model_validate(payload)


def test_null_keyword_wording_preserves_existing_serialization_and_digest() -> None:
    """Null and omitted wording both retain the legacy Question Set identity."""
    original = QuestionSet.model_validate(_question_set())
    payload = _question_set()
    payload["questions"][0]["queries"][0]["keyword_query"] = None
    payload["content_digest"] = original.content_digest
    assert QuestionSet.model_validate(payload) == original
    assert "keyword_query" not in original.questions[0].queries[0].model_dump()


def test_keyword_alternatives_preserve_order_and_participate_in_digest() -> None:
    payload = _question_set()
    wordings = [
        "maturities",
        "term debt",
        "commercial paper",
        "loans",
        "principal payments",
    ]
    payload["questions"][0]["queries"][0]["keyword_query"] = wordings
    question_set = QuestionSet.model_validate(payload)

    assert question_set.questions[0].queries[0].keyword_query == tuple(wordings)
    assert (
        question_set.model_dump(mode="json")["questions"][0]["queries"][0][
            "keyword_query"
        ]
        == wordings
    )
    assert (
        QuestionSet.model_validate_json(question_set.model_dump_json()) == question_set
    )
    payload["questions"][0]["queries"][0]["keyword_query"] = list(reversed(wordings))
    assert (
        QuestionSet.model_validate(payload).content_digest
        != question_set.content_digest
    )


@pytest.mark.parametrize("wordings", [[], [""], ["maturities", "  "], [None], [42]])
def test_keyword_alternatives_reject_empty_or_invalid_entries(wordings: object) -> None:
    payload = _question_set()
    payload["questions"][0]["queries"][0]["keyword_query"] = wordings
    with pytest.raises(ValidationError):
        QuestionSet.model_validate(payload)


def test_digest_changes_when_content_or_order_changes_and_rejects_stale_digest() -> (
    None
):
    original = _question_set()
    first = QuestionSet.model_validate(original)

    changes = []
    for field, value in (
        ("research_question", "Where does revenue come from?"),
        ("answer_guidance", "Focus on services."),
        ("category", "operations"),
    ):
        changed = _question_set()
        changed["questions"][0][field] = value
        changes.append(changed)
    for field, value in (
        ("query", "sales by segment"),
        ("result_limit", 6),
        ("filters", {"filing_section": "business"}),
    ):
        changed = _question_set()
        changed["questions"][0]["queries"][0][field] = value
        changes.append(changed)

    reordered = _question_set()
    second = _question_set()["questions"][0]
    second["question_id"] = "risks"
    second["queries"][0]["question_id"] = "risks"
    second["queries"][0]["query_id"] = "risks-query"
    reordered["questions"].append(second)
    forward_digest = QuestionSet.model_validate(reordered).content_digest
    reordered["questions"].reverse()
    assert QuestionSet.model_validate(reordered).content_digest != forward_digest

    query_order = _question_set()
    second_query = dict(query_order["questions"][0]["queries"][0])
    second_query["query_id"] = "revenue-growth"
    second_query["query"] = "revenue growth by segment"
    query_order["questions"][0]["queries"].append(second_query)
    forward_digest = QuestionSet.model_validate(query_order).content_digest
    query_order["questions"][0]["queries"].reverse()
    assert QuestionSet.model_validate(query_order).content_digest != forward_digest

    for changed in changes:
        assert (
            QuestionSet.model_validate(changed).content_digest != first.content_digest
        )
        changed["content_digest"] = first.content_digest
        with pytest.raises(ValidationError, match="content_digest"):
            QuestionSet.model_validate(changed)


def test_question_set_rejects_empty_collections_duplicate_ids_and_mismatched_query() -> (
    None
):
    for field in ("questions",):
        changed = _question_set()
        changed[field] = []
        with pytest.raises(ValidationError):
            QuestionSet.model_validate(changed)

    changed = _question_set()
    changed["questions"][0]["queries"] = []
    with pytest.raises(ValidationError):
        QuestionSet.model_validate(changed)

    changed = _question_set()
    changed["questions"].append(_question_set()["questions"][0])
    with pytest.raises(ValidationError, match="question IDs"):
        QuestionSet.model_validate(changed)

    changed = _question_set()
    duplicate = dict(changed["questions"][0]["queries"][0])
    changed["questions"][0]["queries"].append(duplicate)
    with pytest.raises(ValidationError, match="query IDs"):
        QuestionSet.model_validate(changed)

    changed = _question_set()
    second_question = _question_set()["questions"][0]
    second_question["question_id"] = "risks"
    second_question["queries"][0]["question_id"] = "risks"
    changed["questions"].append(second_question)
    with pytest.raises(ValidationError, match="query IDs"):
        QuestionSet.model_validate(changed)

    changed = _question_set()
    changed["questions"][0]["queries"][0]["question_id"] = "other"
    with pytest.raises(ValidationError, match="must match"):
        QuestionSet.model_validate(changed)


def test_fixed_queries_share_bounds_and_reject_scope_fields() -> None:
    for query_change in (
        {"query": " "},
        {"result_limit": 0},
        {"result_limit": 21},
        {"filters": {"unknown": "value"}},
        {"filters": {"cik": "0000320193"}},
        {"ticker": "AAPL"},
        {"processing_job_id": "other"},
    ):
        changed = _question_set()
        changed["questions"][0]["queries"][0].update(query_change)
        with pytest.raises(ValidationError):
            QuestionSet.model_validate(changed)
