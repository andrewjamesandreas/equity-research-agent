"""Offline numeric coverage from saved assessment outputs."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from click.testing import CliRunner

from evaluation.sec_extraction.records import CaseMeasurement
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.numeric_coverage import (
    score_numeric_coverage,
)
from evaluation.sec_extraction.cli import main
from app.config.strict_yaml_loader import load_yaml_mapping


EXAMPLE = Path(__file__).parents[1] / "fixtures/sec_extraction/wearables-coverage.yaml"


@pytest.fixture(scope="module")
def wearables_measurement_payload():
    return load_yaml_mapping(EXAMPLE)


def test_saved_wearables_coverage_is_repeatable_and_reports_missing_delta():
    command = ["numeric-coverage", str(EXAMPLE)]

    first = CliRunner().invoke(main, command)
    second = CliRunner().invoke(main, command)

    assert first.exit_code == second.exit_code == 0
    assert first.output == second.output
    case = json.loads(first.output)["cases"][0]
    assert case["fields"]["findings"]["source_amounts"]["present"] == 2
    assert case["fields"]["findings"]["source_amounts"]["expected"] == 2
    assert case["fields"]["findings"]["derived_deltas"]["present"] == 0
    assert case["fields"]["findings"]["derived_deltas"]["expected"] == 1
    assert case["key_digest"]
    assert case["output_digest"]


@pytest.mark.parametrize(
    ("statement", "amount_ids", "delta_ids"),
    [
        (
            "Sales were $35,577 million (2025) and $35,686 million (2026).",
            ("wearables-2025", "wearables-2026"),
            (),
        ),
        ("Sales were $35,686 million.", ("wearables-2025",), ()),
        ("Sales were 135577 or 35,577.1, as noted in [35,577].", (), ()),
        ("Sales were discussed [[35,577]] [35686].", (), ()),
        (
            "Wearables were addressed [35,686](https://filing.example/?line=35577).",
            (),
            (),
        ),
        (
            "Sales were ($35,577). The change was ($109 million).",
            (),
            ("wearables-delta",),
        ),
        ("Sales fell by ($109) million.", (), ("wearables-delta",)),
        ("See fiscal labels 2026-109 and 2025/35577.", (), ()),
        ("Sales were − $35,577m. Other sales were − $35,686.", (), ()),
        (
            "Sales were $35.686 billion and $35,577m. The change was −$109 million.",
            ("wearables-2025", "wearables-2026"),
            ("wearables-delta",),
        ),
        ("Sales were $35.69 billion and $35.58 billion.", (), ()),
        ("The decrease was $ − 109 million.", (), ("wearables-delta",)),
        ("- 35,577 million was the current period amount.", ("wearables-2026",), ()),
        (
            "Sales were $35,577 million, or 35577. The change was +$109 million.",
            ("wearables-2026",),
            (),
        ),
    ],
)
def test_findings_score_presence_against_declared_figures_and_delta_forms(
    statement, amount_ids, delta_ids, wearables_measurement_payload
):
    payload = deepcopy(wearables_measurement_payload)
    payload["assessment"]["findings"][0]["statement"] = statement
    del payload["output_digest"]
    measurement = CaseMeasurement.model_validate(payload)

    score = score_numeric_coverage(measurement)

    findings = score.fields["findings"]
    assert findings.source_amounts.present_ids == amount_ids
    assert findings.source_amounts.present == len(amount_ids)
    assert findings.derived_deltas.present_ids == delta_ids
    assert score.fields["answer"].source_amounts.present == 2
    assert score.fields["answer"].derived_deltas.expected == 0


@pytest.mark.parametrize(
    ("statement", "matches"),
    [
        ("Wearables sales fell by $109 million.", True),
        ("Wearables sales were $35,686 million and fell by $109 million.", True),
        ("The calculated decrease is $109 million.", True),
        ("Wearables sales recorded a decrease of $109 million.", True),
        ("Wearables sales decreased by $109 million.", True),
        ("Wearables sales were $109 million lower.", True),
        ("Wearables sales were 109 million dollars lower.", True),
        ("Wearables sales fell to $109 million.", False),
        ("Wearables sales rose by $109 million.", False),
        ("Wearables sales were $109 million.", False),
        ("Wearables sales have not decreased by $109 million.", False),
        ("Wearables sales were not $109 million lower.", False),
    ],
)
def test_negative_delta_matches_explicit_decreases_without_case_specific_forms(
    statement, matches, wearables_measurement_payload
):
    payload = deepcopy(wearables_measurement_payload)
    key = payload["case"]["numeric_answer_key"]
    key["derived_deltas"][0]["equivalent_forms"] = []
    payload["assessment"]["findings"][0]["statement"] = statement
    del payload["output_digest"]
    measurement = CaseMeasurement.model_validate(payload)

    score = score_numeric_coverage(measurement)

    delta = score.fields["findings"].derived_deltas
    assert delta.present_ids == (("wearables-delta",) if matches else ())


def test_prose_decrease_sign_applies_to_delta_values_only(
    wearables_measurement_payload,
):
    payload = deepcopy(wearables_measurement_payload)
    key = payload["case"]["numeric_answer_key"]
    key["source_amounts"][0]["value"] = "0"
    key["source_amounts"][1]["value"] = "109"
    key["derived_deltas"][0]["equivalent_forms"] = []
    payload["assessment"]["findings"][0]["statement"] = "Sales fell by $109 million."
    del payload["output_digest"]
    measurement = CaseMeasurement.model_validate(payload)

    findings = score_numeric_coverage(measurement).fields["findings"]

    assert findings.source_amounts.present_ids == ("wearables-2026",)
    assert findings.derived_deltas.present_ids == ()


@pytest.mark.parametrize("reported_percentage", ["(4)%", "(4%)", "( 4 ) %"])
def test_accounting_percentages_match_negative_source_figures(
    reported_percentage, wearables_measurement_payload
):
    payload = deepcopy(wearables_measurement_payload)
    key = payload["case"]["numeric_answer_key"]
    key["derived_deltas"].clear()
    for amount, value in zip(key["source_amounts"], ["-4", "4"], strict=True):
        amount.update(unit="percent", value=value, equivalent_forms=[])
    statement = f"The filing reports {reported_percentage}."
    payload["assessment"]["answer"] = statement
    payload["assessment"]["findings"][0]["statement"] = statement
    del payload["output_digest"]
    measurement = CaseMeasurement.model_validate(payload)

    score = score_numeric_coverage(measurement)

    assert score.fields["findings"].source_amounts.present_ids == ("wearables-2025",)
    assert score.fields["answer"].source_amounts.present_ids == ("wearables-2025",)


def test_flat_delta_is_zero_and_missing_comparison_is_not_applicable(
    wearables_measurement_payload,
):
    payload = deepcopy(wearables_measurement_payload)
    key = payload["case"]["numeric_answer_key"]
    key["source_amounts"][0]["value"] = key["source_amounts"][1]["value"]
    del payload["output_digest"]
    payload["assessment"]["findings"][0]["statement"] = "Change was 0 million."
    flat = CaseMeasurement.model_validate(payload)
    key["source_amounts"].pop(0)
    key["derived_deltas"].clear()
    single_period = CaseMeasurement.model_validate(payload)

    flat_score = score_numeric_coverage(flat).fields["findings"].derived_deltas
    single_score = (
        score_numeric_coverage(single_period).fields["findings"].derived_deltas
    )

    assert flat_score.present == flat_score.expected == 1
    assert single_score.present == single_score.expected == 0


def test_legacy_fixture_without_numeric_labels_keeps_its_digest():
    fixtures = load_reviewed_fixtures(EXAMPLE.with_name("fixtures.yaml"))

    assert (
        fixtures.digest
        == "1bf2dc56b75dbee71e95f238487230c843d976b867100a0637a388290a9126ba"
    )
