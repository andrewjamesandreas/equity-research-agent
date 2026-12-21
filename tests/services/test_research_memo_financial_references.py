"""Versioned memo references preserve prose and separate evidence namespaces."""

from uuid import UUID

import pytest

from app.services.research_jobs.research_memo.output import (
    MemoReferenceError,
    ResearchMemoOutput,
    validate_filings_only_memo_references,
    validate_memo_references,
)


PASSAGE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
FINANCIAL_ID = UUID("550e8400-e29b-41d4-a716-446655440001")


def test_allowed_financial_and_passage_markers_preserve_exact_text():
    text = (
        f"# Revenue\nRevenue grew. [[financial:{FINANCIAL_ID}]] "
        f"[[passage:{PASSAGE_ID}]]\n"
    )
    output = ResearchMemoOutput(
        research_memo=text, assumptions=[], ranked_research_backlog=[]
    )

    references = validate_memo_references(
        output,
        permitted_passage_ids={PASSAGE_ID},
        permitted_financial_ids={FINANCIAL_ID},
        validator_version="memo-references/v2",
    )

    assert references.cited_passage_ids == (PASSAGE_ID,)
    assert references.cited_financial_ids == (FINANCIAL_ID,)
    assert output.research_memo == text


@pytest.mark.parametrize("kind", ["financial", "passage"])
@pytest.mark.parametrize(
    "suffix",
    [
        ":not-a-uuid]]",
        f":{FINANCIAL_ID}",
        f":{FINANCIAL_ID}]",
        "]]",
        "",
        f" {FINANCIAL_ID}]]",
        f":{FINANCIAL_ID.hex}]]",
        f":{{{FINANCIAL_ID}}}]]",
        f": {FINANCIAL_ID}]]",
        f":{FINANCIAL_ID} ]]",
        f"extra:{FINANCIAL_ID}]]",
    ],
)
def test_malformed_reserved_markers_report_unicode_field_offset(kind, suffix):
    output = ResearchMemoOutput(
        research_memo=f"📊 £. [[{kind}{suffix}",
        assumptions=[],
        ranked_research_backlog=[],
    )

    with pytest.raises(MemoReferenceError, match="expected ") as error:
        validate_memo_references(
            output,
            permitted_passage_ids={FINANCIAL_ID},
            permitted_financial_ids={FINANCIAL_ID},
            validator_version="memo-references/v2",
        )

    assert error.value.field_path == "research_memo"
    assert error.value.offset == 5
    assert f"[[{kind}:<uuid>]]" in str(error.value)


@pytest.mark.parametrize("kind", ["financial", "passage"])
def test_reference_namespaces_cannot_authorize_each_other(kind):
    output = ResearchMemoOutput(
        research_memo=f"Revenue. [[{kind}:{FINANCIAL_ID}]]",
        assumptions=[],
        ranked_research_backlog=[],
    )

    with pytest.raises(MemoReferenceError, match=str(FINANCIAL_ID)) as error:
        validate_memo_references(
            output,
            permitted_passage_ids={FINANCIAL_ID} if kind == "financial" else set(),
            permitted_financial_ids={FINANCIAL_ID} if kind == "passage" else set(),
            validator_version="memo-references/v2",
        )

    assert error.value.field_path == "research_memo"
    assert error.value.offset == 9
    assert "permitted" in str(error.value)


@pytest.fixture
def complete_output_data():
    return {
        "research_memo": "Growth.",
        "assumptions": [
            {
                "premise": "Growth persists.",
                "basis": "Revenue history.",
                "uncertainty": "Future demand.",
                "implications": "Durable profits.",
            }
        ],
        "ranked_research_backlog": [
            {
                "question": "How durable is growth?",
                "impact": "high",
                "uncertainty": "medium",
                "rationale": "Growth affects value.",
                "evidence_needed": "Historical orders.",
                "possible_implications": "Orders indicate future demand.",
            }
        ],
    }


@pytest.mark.parametrize("kind", ["financial", "passage"])
@pytest.mark.parametrize("marker_kind", ["allowed", "foreign", "malformed"])
@pytest.mark.parametrize(
    ("section", "field", "field_path"),
    [
        (None, "research_memo", "research_memo"),
        ("assumptions", "premise", "assumptions[0].premise"),
        ("assumptions", "basis", "assumptions[0].basis"),
        ("assumptions", "uncertainty", "assumptions[0].uncertainty"),
        ("assumptions", "implications", "assumptions[0].implications"),
        ("ranked_research_backlog", "question", "ranked_research_backlog[0].question"),
        (
            "ranked_research_backlog",
            "rationale",
            "ranked_research_backlog[0].rationale",
        ),
        (
            "ranked_research_backlog",
            "evidence_needed",
            "ranked_research_backlog[0].evidence_needed",
        ),
        (
            "ranked_research_backlog",
            "possible_implications",
            "ranked_research_backlog[0].possible_implications",
        ),
    ],
)
def test_every_language_field_checks_both_namespaces(
    complete_output_data, kind, marker_kind, section, field, field_path
):
    target = (
        complete_output_data if section is None else complete_output_data[section][0]
    )
    marker_identity = "not-a-uuid" if marker_kind == "malformed" else FINANCIAL_ID
    target[field] = f"📊 £. [[{kind}:{marker_identity}]]"
    output = ResearchMemoOutput.model_validate(complete_output_data)
    allowed_ids = {FINANCIAL_ID} if marker_kind == "allowed" else set()

    if marker_kind == "allowed":
        references = validate_memo_references(
            output,
            permitted_passage_ids=allowed_ids,
            permitted_financial_ids=allowed_ids,
            validator_version="memo-references/v2",
        )
        if kind == "financial":
            assert references.cited_financial_ids == (FINANCIAL_ID,)
            assert references.cited_passage_ids == ()
        else:
            assert references.cited_passage_ids == (FINANCIAL_ID,)
            assert references.cited_financial_ids == ()
    else:
        with pytest.raises(MemoReferenceError) as error:
            validate_memo_references(
                output,
                permitted_passage_ids=allowed_ids,
                permitted_financial_ids=allowed_ids,
                validator_version="memo-references/v2",
            )
        assert error.value.field_path == field_path
        assert error.value.offset == 5


def test_filings_only_citation_must_appear_in_memo_body(complete_output_data):
    marker = f"[[passage:{PASSAGE_ID}]]"
    complete_output_data["ranked_research_backlog"][0]["rationale"] += f" {marker}"
    output = ResearchMemoOutput.model_validate(complete_output_data)

    with pytest.raises(MemoReferenceError, match="in the memo body"):
        validate_filings_only_memo_references(
            output, {PASSAGE_ID}, validator_version="memo-references/v2"
        )

    references = validate_filings_only_memo_references(
        output.model_copy(update={"research_memo": f"Growth. {marker}"}),
        {PASSAGE_ID},
        validator_version="memo-references/v2",
    )
    assert references.cited_passage_ids == (PASSAGE_ID,)


def test_unique_citations_follow_field_order_and_ranked_backlog(complete_output_data):
    second = UUID("00000000-0000-0000-0000-000000000002")
    third = UUID("00000000-0000-0000-0000-000000000003")
    fourth = UUID("00000000-0000-0000-0000-000000000004")
    complete_output_data["research_memo"] = (
        f"[[financial:{second}]][[passage:{PASSAGE_ID}]]"
        f"[[financial:{FINANCIAL_ID}]] [[financial:{second}]]"
    )
    complete_output_data["assumptions"][0]["basis"] = f"[[financial:{third}]]"
    backlog = complete_output_data["ranked_research_backlog"][0]
    complete_output_data["ranked_research_backlog"] = [
        {**backlog, "impact": "low", "question": f"[[financial:{fourth}]]"},
        {**backlog, "question": f"[[financial:{PASSAGE_ID}]] [[passage:{second}]]"},
    ]

    references = validate_memo_references(
        ResearchMemoOutput.model_validate(complete_output_data),
        permitted_passage_ids={PASSAGE_ID, second},
        permitted_financial_ids={PASSAGE_ID, FINANCIAL_ID, second, third, fourth},
        validator_version="memo-references/v2",
    )

    assert references.cited_financial_ids == (
        second,
        FINANCIAL_ID,
        third,
        PASSAGE_ID,
        fourth,
    )
    assert references.cited_passage_ids == (PASSAGE_ID, second)


@pytest.mark.parametrize("version", ["passage-references/v1", "memo-references/v3", ""])
def test_unsupported_versions_fail_without_falling_back(version):
    output = ResearchMemoOutput(
        research_memo="Uncited assertion.", assumptions=[], ranked_research_backlog=[]
    )

    with pytest.raises(ValueError, match="Unsupported memo reference validator"):
        validate_memo_references(
            output,
            permitted_passage_ids=set(),
            permitted_financial_ids=set(),
            validator_version=version,
        )


def test_uncited_claims_and_other_markdown_are_allowed_without_semantic_judgment():
    output = ResearchMemoOutput(
        research_memo="Unsupported cause. [Other link](https://example.test)",
        assumptions=[],
        ranked_research_backlog=[],
    )

    references = validate_memo_references(
        output,
        permitted_passage_ids={PASSAGE_ID},
        permitted_financial_ids={FINANCIAL_ID},
        validator_version="memo-references/v2",
    )

    assert references.cited_passage_ids == ()
    assert references.cited_financial_ids == ()


@pytest.mark.parametrize("kind", ["financial", "passage"])
def test_markers_in_code_blocks_are_checked(kind):
    output = ResearchMemoOutput(
        research_memo=f"```\n[[{kind}:not-a-uuid]]\n```",
        assumptions=[],
        ranked_research_backlog=[],
    )

    with pytest.raises(MemoReferenceError) as error:
        validate_memo_references(
            output,
            permitted_passage_ids=set(),
            permitted_financial_ids=set(),
            validator_version="memo-references/v2",
        )

    assert error.value.offset == 4


def test_uppercase_hyphenated_ids_preserve_marker_spelling():
    text = f"[[financial:{str(FINANCIAL_ID).upper()}]]"
    output = ResearchMemoOutput(
        research_memo=text, assumptions=[], ranked_research_backlog=[]
    )

    references = validate_memo_references(
        output,
        permitted_passage_ids=set(),
        permitted_financial_ids={FINANCIAL_ID},
        validator_version="memo-references/v2",
    )

    assert references.cited_financial_ids == (FINANCIAL_ID,)
    assert output.research_memo == text
