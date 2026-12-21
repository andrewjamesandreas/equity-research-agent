"""Recorded evidence and bounded case selection without paid calls."""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sec_extraction_test_fixtures import (
    evaluation_plan,
    isolated_question_provider,
    prepared_inputs_file,
    reference_span_proposal,
    word_span_inputs,
)

from evaluation.sec_extraction import run as cli
from evaluation.sec_extraction.configuration import (
    candidate_configuration,
)
from evaluation.sec_extraction.checkpoint_contract import OfflineRunCheckpoint
from evaluation.sec_extraction.measure import measure_extraction
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import ExtractionRun
from evaluation.sec_extraction.fixtures import (
    ReviewedCase,
    ReviewedFixtureSet,
    load_reviewed_fixtures,
)
from app.services.research_jobs.question_assessment.agent import question_agent


FIXTURES = Path(__file__).parents[1] / "fixtures/sec_extraction/fixtures.yaml"


def test_expanded_real_benchmark_coverage_and_frozen_provenance():
    folder = Path(cli.__file__).parent / "benchmarks"
    source = folder / "fixtures-real-expanded.yaml"
    review = json.loads((folder / "fixtures-real-expanded-review.json").read_text())

    cases = load_reviewed_fixtures(source).cases
    counts = Counter(tag for record in review["cases"] for tag in record["tags"])
    issuer_forms = {
        (record["issuer"], record["form_type"]) for record in review["cases"]
    }

    assert len(cases) == len(review["cases"]) == 36
    assert sha256(source.read_bytes()).hexdigest() == review["fixture_sha256"]
    assert len({issuer for issuer, _ in issuer_forms}) >= 4
    assert {form for _, form in issuer_forms} == {"10-K", "10-Q", "8-K"}
    assert counts >= Counter(
        financial_table=8, prose=8, missing_evidence=6, multiple_passages=4
    )
    assert review["holdout_issuer"] in {issuer for issuer, _ in issuer_forms}
    for case, record in zip(cases, review["cases"], strict=True):
        selected = case.question_input()
        sources = {item.evidence_ref: item.source for item in selected.evidence}
        assert case.case_id == record["case_id"]
        assert selected.content_digest == record["input_digest"]
        assert selected.context.ticker == record["issuer"]
        assert selected.evidence[0].source.form_type == record["form_type"]
        assert record["reviewer"] and record["reviewed_on"] and record["review_reason"]
        assert "accepted" in record["review_status"]
        assert [
            (
                item["document_sha256"],
                item["chunk_sha256"],
                item["original_start"],
                item["original_end"],
            )
            for item in record["sources"]
        ] == [
            (
                source.document_sha256,
                source.chunk_content_sha256,
                source.start_offset,
                source.end_offset,
            )
            for source in sources.values()
        ]
        for passage, frozen in zip(
            case.reference_proposal.passages, record["reference_ranges"], strict=True
        ):
            cited_source = sources[frozen["evidence_ref"]]
            start = frozen["start"] - cited_source.start_offset
            end = frozen["end"] - cited_source.start_offset
            assert passage.evidence_ref == frozen["evidence_ref"]
            assert cited_source.content[start:end] == passage.exact_excerpt
    extract = Path(__file__).parents[1] / (
        "fixtures/sec_edgar/0001604028-26-000037/wms-20260630.htm"
    )
    assert (
        sha256(extract.read_bytes()).hexdigest()
        == review["wms_compact_extract"]["extract_sha256"]
    )


def test_second_review_pins_real_case_inputs_and_original_ranges():
    folder = Path(cli.__file__).parent / "benchmarks"
    source = folder / "fixtures-real.yaml"
    review = json.loads((folder / "fixtures-real-review.json").read_text())
    fixtures = load_reviewed_fixtures(source)

    assert sha256(source.read_bytes()).hexdigest() == review["fixture_sha256"]
    assert [case.case_id for case in fixtures.cases] == [
        case["case_id"] for case in review["cases"]
    ]
    for case, frozen in zip(fixtures.cases, review["cases"], strict=True):
        question_input = case.question_input()
        assert question_input.content_digest == frozen["input_digest"]
        assert case.expected_status == frozen["expected_status"]
        assert {
            evidence.evidence_ref: evidence.source.chunk_content_sha256
            for evidence in question_input.evidence
        } == frozen["source_sha256"]
        for proposed, selected in zip(
            case.reference_proposal.passages, frozen["reference_ranges"], strict=True
        ):
            source_text = next(
                evidence.source.content
                for evidence in question_input.evidence
                if evidence.evidence_ref == selected["evidence_ref"]
            )
            assert (
                proposed.exact_excerpt
                == source_text[selected["start"] : selected["end"]]
            )


@pytest.fixture
def recorded_case():
    case = load_reviewed_fixtures(FIXTURES).cases[0]
    payload = case.model_dump(mode="json")
    payload["case_id"] = "recorded-supported"
    payload["recorded_source"] = {
        "origin": "Synthetic recorded-input contract test; no real filing or retrieval.",
        "input": case.question_input().model_dump(mode="json"),
    }
    return ReviewedCase.model_validate(payload)


def test_recorded_case_reuses_source_identities_without_exposing_labels(recorded_case):
    question_input = recorded_case.question_input()

    assert question_input == recorded_case.recorded_source.input
    assert question_input.evidence[0].source.content == recorded_case.evidence[0]
    assert "reference_proposal" not in question_input.model_dump_json()
    assert "required_qualifiers" not in question_input.model_dump_json()
    assert "review_notes" not in question_input.model_dump_json()


@pytest.mark.parametrize(
    "field,value",
    [
        ("question", "A different question"),
        ("evidence", ["Altered evidence"]),
        ("guidance", "Altered guidance"),
    ],
)
def test_recorded_case_rejects_question_or_evidence_drift(recorded_case, field, value):
    data = recorded_case.model_dump(mode="json")
    data[field] = value

    with pytest.raises(ValueError, match="Recorded input differs"):
        ReviewedCase.model_validate(data)


def test_recorded_source_rejects_checksum_drift(recorded_case):
    data = recorded_case.model_dump(mode="json")
    data["recorded_source"]["input"]["evidence"][0]["source"]["content"] += "!"

    with pytest.raises(ValueError, match="checksum"):
        ReviewedCase.model_validate(data)


async def test_recorded_evidence_runs_through_assessment_and_report_replay(
    recorded_case,
):
    def respond(messages, info):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    reference_span_proposal(recorded_case).model_dump(mode="json"),
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    fixtures = ReviewedFixtureSet(
        fixture_id="recorded/v1", review_identity="test", cases=(recorded_case,)
    )
    prices = TokenPrices(
        model="gpt-6-luna",
        input_per_million=0.3,
        output_per_million=1.5,
        source="synthetic test prices",
        checked_on="2026-11-15",
    )
    configuration = candidate_configuration()
    with (
        isolated_question_provider(),
        models.override_allow_model_requests(False),
        question_agent.override(model=FunctionModel(respond)),
    ):
        run = await measure_extraction(
            evaluation_plan(
                fixtures,
                configuration,
                prices,
                prepared_inputs=word_span_inputs(fixtures),
            ),
            mode="fake",
            checkpoint=OfflineRunCheckpoint(),
        )

    recovered = ExtractionRun.model_validate_json(run.model_dump_json())
    measurement = recovered.cases[0]
    assert measurement.failure is None
    assert measurement.input == recorded_case.recorded_source.input
    assert (
        measurement.assessment.passages[0].source
        == measurement.input.evidence[0].source
    )
    assert (
        measurement.case.recorded_source.origin == recorded_case.recorded_source.origin
    )
    assert recovered.fixture_digest == run.fixture_digest


def test_synthetic_serialization_preserves_historical_case_fields():
    original = yaml.safe_load(FIXTURES.read_text())["cases"][0]
    case = ReviewedCase.model_validate(original)
    # Historical serialization already included the proposal's optional offset.
    original["reference_proposal"]["passages"][0]["start_offset"] = None

    assert case.model_dump(mode="json") == original
    assert "recorded_source" not in case.model_dump_json()


def test_validation_only_selects_cases_without_calling_models(
    monkeypatch, tmp_path, recorded_case
):
    def unexpected_call(*args, **kwargs):
        pytest.fail("Validation must not dispatch models")

    monkeypatch.setattr(cli, "evaluate_extraction", unexpected_call)
    fixture = ReviewedFixtureSet(
        fixture_id="recorded-contract/v1",
        review_identity="test",
        cases=(recorded_case,),
    )
    path = tmp_path / "fixtures.yaml"
    path.write_text(yaml.safe_dump(fixture.model_dump(mode="json")))
    result = CliRunner().invoke(
        cli.main,
        [
            "--validate-only",
            "--fixtures",
            str(path),
            "--case",
            recorded_case.case_id,
            "--prepared-inputs",
            prepared_inputs_file(tmp_path, fixture),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Validated 1 cases" in result.output
    assert "no model calls" in result.output


def test_validation_rejects_reference_quote_that_is_not_in_selected_evidence(tmp_path):
    payload = yaml.safe_load(FIXTURES.read_text())
    payload["cases"][0]["reference_proposal"]["passages"][0]["exact_excerpt"] = (
        "Invented quotation"
    )
    path = tmp_path / "fixtures.yaml"
    path.write_text(yaml.safe_dump(payload))

    result = CliRunner().invoke(cli.main, ["--validate-only", "--fixtures", str(path)])

    assert result.exit_code != 0
    assert "not an exact quotation" in result.output


@pytest.mark.parametrize(
    "arguments, message",
    [
        (["--validate-only", "--case", "missing"], "Unknown case IDs"),
        (["--live", "--validate-only"], "Choose --live or --validate-only"),
        (
            ["--live", "--resume", "--case", "supported"],
            "--resume reuses the full saved report",
        ),
        (["--validate-only", "--max-requests", "0"], "request ceiling"),
    ],
)
def test_case_selection_and_validation_reject_invalid_requests(
    tmp_path, arguments, message
):
    prepared = prepared_inputs_file(tmp_path, load_reviewed_fixtures(FIXTURES))
    result = CliRunner().invoke(
        cli.main,
        [*arguments, "--fixtures", str(FIXTURES), "--prepared-inputs", prepared],
    )

    assert result.exit_code != 0
    assert message in result.output
