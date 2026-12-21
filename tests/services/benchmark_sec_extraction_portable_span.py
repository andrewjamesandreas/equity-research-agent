"""Portable span evaluation preflight through the public CLI."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import TypeAdapter

from evaluation.sec_extraction import run as cli
from evaluation.sec_extraction.benchmark_bundle import (
    DEFAULT_BUNDLE_DIR,
)
from evaluation.sec_extraction.configuration import (
    load_assessment_evaluation_configuration,
)
from evaluation.sec_extraction.plan import recover_prepared_case_input
from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from app.services.research_jobs.question_assessment import visible_request
from app.services.research_jobs.question_assessment.span_manifest import (
    FrozenSpanManifest,
    render_span_manifest,
)


BENCHMARKS = Path(cli.__file__).parent / "benchmarks"
FIXTURES = DEFAULT_BUNDLE_DIR / "fixtures-span-12.yaml"
PREPARED = DEFAULT_BUNDLE_DIR / "span-12-prepared.json"
CONFIGURATION = BENCHMARKS / "span-12-control.yaml"
CASE_ID = "q01-annual-product-revenue-mix-10k"


def _arguments(prepared: Path) -> list[str]:
    return [
        "--fixtures",
        str(FIXTURES),
        "--configuration",
        str(CONFIGURATION),
        "--prepared-inputs",
        str(prepared),
    ]


def test_portable_span_benchmark_preflights_all_twelve_cases():
    result = CliRunner().invoke(cli.main, ["--validate-only", *_arguments(PREPARED)])

    assert result.exit_code == 0, result.output
    assert "Validated 12 cases and run bounds; no model calls." in result.output


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ("missing", "Missing prepared case IDs"),
        ("swap", f"Case {CASE_ID}"),
        ("tampered", f"Case {CASE_ID}"),
        ("reprojected", "Prepared span manifest differs from its pinned digest"),
    ],
)
def test_span_cli_refuses_incompatible_prepared_inputs(
    tmp_path, edit, message, monkeypatch
):
    snapshots = json.loads(PREPARED.read_bytes())
    if edit == "missing":
        del snapshots[CASE_ID]
    elif edit == "swap":
        snapshots[CASE_ID] = snapshots["aapl-distribution-share"]
    elif edit == "tampered":
        snapshots[CASE_ID]["manifest"]["sources"][0]["chunk_sha256"] = "0" * 64
    else:
        snapshot = snapshots[CASE_ID]
        manifest = snapshot["manifest"]
        selectable = next(span for span in manifest["spans"] if span["selectable"])
        selectable["selectable"] = False
        del manifest["digest"]
        manifest["digest"] = sha256(
            json.dumps(
                manifest,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        frozen = TypeAdapter(FrozenSpanManifest).validate_python(manifest)
        question_input = load_reviewed_fixtures(FIXTURES).cases[0].question_input()
        rendered = render_span_manifest(question_input, frozen)
        snapshot["model_visible_input"] = rendered
        snapshot["model_visible_digest"] = sha256(rendered.encode()).hexdigest()
    prepared = tmp_path / "prepared.json"
    prepared.write_text(json.dumps(snapshots))
    monkeypatch.setattr(
        cli,
        "evaluate_extraction",
        lambda *_, **__: pytest.fail("Incompatible input reached live evaluation."),
    )

    result = CliRunner().invoke(cli.main, ["--live", *_arguments(prepared)])

    assert result.exit_code == 2
    assert message in result.output


def test_span_cli_passes_verified_inputs_and_source_to_live_evaluation(monkeypatch):
    async def observe(plan, *_args, **_kwargs):
        assert list(plan.prepared_inputs) == [
            case.case_id for case in plan.fixtures.cases
        ]
        assert all(
            plan.prepared_inputs[case.case_id].source_snapshot_digest
            == case.question_input().content_digest
            for case in plan.fixtures.cases
        )
        assert (
            plan.source_documents["prepared_inputs"].sha256
            == sha256(PREPARED.read_bytes()).hexdigest()
        )
        raise ValueError("Observed the call before any provider dispatch.")

    monkeypatch.setattr(cli, "evaluate_extraction", observe)

    result = CliRunner().invoke(cli.main, ["--live", *_arguments(PREPARED)])

    assert "Observed the call before any provider dispatch." in result.output


def test_portable_keys_preserve_signed_incident_changes_and_wms_evidence_gap():
    fixtures = load_reviewed_fixtures(FIXTURES)
    provenance = json.loads(
        FIXTURES.with_name("fixtures-span-12-review.json").read_bytes()
    )
    incident, *_, wms = fixtures.cases
    configuration, _ = load_assessment_evaluation_configuration(CONFIGURATION)
    prepared = recover_prepared_case_input(
        incident, json.loads(PREPARED.read_bytes())[CASE_ID]
    )

    prompt = visible_request.model_visible_request(
        context=incident.question_input().context,
        configuration=configuration,
        prepared=prepared,
    ).prompt

    assert [case.case_id for case in fixtures.cases] == [
        row["case_id"] for row in provenance["cases"]
    ]
    assert provenance["fixture_sha256"] == sha256(FIXTURES.read_bytes()).hexdigest()
    assert provenance["prepared_sha256"] == sha256(PREPARED.read_bytes()).hexdigest()
    assert (
        sha256(prompt.encode()).hexdigest()
        == provenance["incident_parity"]["portable_prompt_sha256"]
    )
    assert "numeric_answer_key" not in prompt and incident.review_notes not in prompt
    assert incident.numeric_answer_key is not None
    key = incident.numeric_answer_key
    assert len(key.source_amounts) == 12
    assert len(key.derived_deltas) == 6
    amounts = {amount.expectation_id: amount.value for amount in key.source_amounts}
    assert {
        delta.expectation_id: amounts[delta.later_amount_id]
        - amounts[delta.earlier_amount_id]
        for delta in key.derived_deltas
    } == {
        "iphone-delta": 44512,
        "mac-delta": 4221,
        "ipad-delta": -94,
        "wearables-delta": -109,
        "services-delta": 14143,
        "total-delta": 62673,
    }
    assert wms.expected_status == "partial"
    assert wms.numeric_answer_key is not None
    (cash,) = wms.numeric_answer_key.source_amounts
    assert (cash.value, cash.period, cash.unit) == (
        154533,
        "unknown",
        "as printed; currency and scale unknown",
    )
    assert not wms.numeric_answer_key.derived_deltas
