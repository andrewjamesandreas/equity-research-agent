"""Model-free checks of the frozen prompt experiment configuration."""

from pathlib import Path

import pytest

from evaluation.sec_extraction import run
from evaluation.sec_extraction.configuration import (
    AssessmentEvaluationEnvelope,
    load_assessment_evaluation_configuration,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.fixtures import load_reviewed_fixtures
from evaluation.sec_extraction.prompt_experiment import (
    prompt_pair_bounds,
    validate_prompt_pair,
)
from app.config.strict_yaml_loader import load_yaml_mapping

BENCHMARKS = Path(run.__file__).parent / "benchmarks"


def test_prompt_pair_rejects_a_shared_rehashed_grader_substitution():
    altered = []
    for filename in ("span-12-control.yaml", "span-12-signed-change.yaml"):
        data = load_yaml_mapping(BENCHMARKS / filename)
        data.pop("content_digest")
        data["reviewer"].pop("content_digest")
        data["reviewer"]["prompt"] = "Apply a different answer grading policy."
        altered.append(AssessmentEvaluationEnvelope.model_validate(data))

    with pytest.raises(ValueError, match="differ from the frozen v1 experiment"):
        validate_prompt_pair(*altered)


def test_prompt_pair_bounds_charge_each_invocation_its_full_token_allowance():
    _, control = load_assessment_evaluation_configuration(
        BENCHMARKS / "span-12-control.yaml"
    )
    # Four cases, three with evidence; both arms run each stage.
    fixtures = load_reviewed_fixtures(
        Path(__file__).parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    )
    prices = TokenPrices.model_validate(load_yaml_mapping(BENCHMARKS / "prices.yaml"))

    bounds = prompt_pair_bounds(fixtures, control, prices)

    # Assessment allowance: 96,000 input at $0.10 and 12,000 output at $0.50.
    assert bounds["assessment"]["invocations"] == 6
    assert bounds["assessment"]["max_estimated_cost_usd"] == pytest.approx(0.0936)
    # Review allowance: 16,000 input at $0.10 and 4,000 output at $0.50.
    assert bounds["review"]["invocations"] == 8
    assert bounds["review"]["max_estimated_cost_usd"] == pytest.approx(0.0288)
    assert bounds["calibration"]["max_estimated_cost_usd"] == pytest.approx(0.0144)
