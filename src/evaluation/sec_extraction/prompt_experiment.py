"""Preflight and compare the frozen current and signed-change prompt arms."""

from collections import Counter
from difflib import unified_diff
from pathlib import Path

import click
import yaml

from evaluation.sec_extraction.benchmark_bundle import (
    BUNDLE_FILES,
    DEFAULT_BUNDLE_DIR,
)
from evaluation.sec_extraction.configuration import (
    AssessmentEvaluationEnvelope,
    load_assessment_evaluation_configuration,
    select_envelope_cases,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.fixtures import (
    BENCHMARKS_DIR,
    ReviewedFixtureSet,
    load_reviewed_fixtures,
)
from evaluation.sec_extraction.frozen_run import (
    FrozenCase,
    FrozenRun,
    SourceDocumentSnapshot,
)
from evaluation.sec_extraction.plan import (
    EvaluationPlan,
    EvaluationRequest,
    plan_evaluation,
    source_document,
)
from evaluation.sec_extraction.prompt_scores import (
    PROMPT_SCORE_VERSION,
    compare_prompt_case_scores,
    prompt_case_scores,
)
from evaluation.sec_extraction.review_controls import (
    CONTROLS,
)
from evaluation.sec_extraction.review_contract import FINDING_REVIEW, review_contract
from evaluation.sec_extraction.reviewer import review_request_snapshot
from app.services.research_jobs.question_assessment.citations import ANSWER_FORMS
from app.services.research_jobs.question_assessment.configuration import (
    SIGNED_CHANGE_INSTRUCTIONS,
    ModelConfiguration,
)
from app.config.strict_yaml_loader import load_yaml_mapping

CONTROL_ID = "sec-extraction-span-12-control"
CANDIDATE_ID = "sec-extraction-span-12-signed-change"
BENCHMARK_ID = "sec-extraction-span-12/v1"
_ENVELOPE_DIGESTS = (
    "f9c7408a228dbd2662fad6c75d0599585416da76e275172e5c8a436ff21c2c1f",
    "f6f1eb41a13212f104cc151b6a5116b12b21960d11a5718a5644df2c7029e963",
)


def signed_change_prompt(instructions: str) -> str:
    """Append the experiment's single instruction change."""
    return f"{instructions.rstrip()}\n\n{SIGNED_CHANGE_INSTRUCTIONS}"


def validate_prompt_pair(
    control: AssessmentEvaluationEnvelope, candidate: AssessmentEvaluationEnvelope
) -> str:
    """Verify the two arms vary only the intended assessor instruction."""
    if (
        (control.envelope_id, candidate.envelope_id) != (CONTROL_ID, CANDIDATE_ID)
        or control.version != "v1"
        or candidate.version != "v1"
        or control.benchmark_id != BENCHMARK_ID
        or len(control.case_ids) != 12
    ):
        raise ValueError(
            "Prompt comparison requires the ordered 12-case control and candidate envelopes"
        )
    envelope_fields = {"envelope_id", "assessment", "content_digest"}
    if control.model_dump(exclude=envelope_fields) != candidate.model_dump(
        exclude=envelope_fields
    ):
        raise ValueError(
            "Prompt comparison requires matching benchmark, grader, and run bounds"
        )
    assessor_fields = {"configuration_id", "instructions", "content_digest"}
    if control.assessment.model_dump(
        exclude=assessor_fields
    ) != candidate.assessment.model_dump(exclude=assessor_fields):
        raise ValueError(
            "Prompt comparison requires identical assessment settings except instructions"
        )
    if candidate.assessment.instructions != signed_change_prompt(
        control.assessment.instructions
    ):
        raise ValueError("Candidate instructions differ from the signed-change prompt")
    assessor, reviewer = control.assessment, control.reviewer
    if (
        assessor.schema_version not in ANSWER_FORMS
        or assessor.model_alias != "gpt-6-luna"
        or assessor.model_settings.get("openai_reasoning_effort") != "low"
        or review_contract(reviewer) is not FINDING_REVIEW
        or reviewer.model_alias != "gpt-6-luna"
        or reviewer.model_settings.get("openai_reasoning_effort") != "high"
        or assessor.provider_route != "litellm/openai"
        or reviewer.provider_route != "litellm/openai"
    ):
        raise ValueError(
            "Prompt comparison requires Luna/low span assessment and the Luna/high v2 grader"
        )
    if (control.content_digest, candidate.content_digest) != _ENVELOPE_DIGESTS:
        raise ValueError("Prompt envelopes differ from the frozen v1 experiment")
    return "\n".join(
        unified_diff(
            control.assessment.instructions.splitlines(),
            candidate.assessment.instructions.splitlines(),
            fromfile="control instructions",
            tofile="signed-change instructions",
            lineterm="",
        )
    )


def _stage_bounds(
    invocations: int, configuration: ModelConfiguration, prices: TokenPrices
) -> dict:
    limits = configuration.execution_limits
    return {
        "invocations": invocations,
        "max_requests": invocations * limits.max_requests,
        "max_estimated_cost_usd": invocations * prices.allowance_cost(limits),
    }


def prompt_pair_bounds(
    fixtures: ReviewedFixtureSet,
    control: AssessmentEvaluationEnvelope,
    prices: TokenPrices,
) -> dict:
    """Report per-stage maxima over both arms and the envelope allowances."""
    return {
        "assessment": _stage_bounds(
            2 * sum(bool(case.evidence) for case in fixtures.cases),
            control.assessment,
            prices,
        ),
        "review": _stage_bounds(2 * len(fixtures.cases), control.reviewer, prices),
        "envelope_allowance": {
            "max_requests": 2 * control.max_requests,
            "max_estimated_cost_usd": 2 * control.max_estimated_cost_usd,
        },
        "calibration": _stage_bounds(len(CONTROLS), control.reviewer, prices),
    }


def _arm_plan(
    envelope: AssessmentEvaluationEnvelope,
    fixtures: ReviewedFixtureSet,
    prices: TokenPrices,
    prepared: SourceDocumentSnapshot,
) -> EvaluationPlan:
    """Plan one arm, which preflights it against its envelope's ceilings."""
    return plan_evaluation(
        EvaluationRequest(
            fixtures=fixtures,
            assessment=envelope.assessment,
            prices=prices,
            envelope=envelope,
            prepared_source=prepared,
        )
    )


def preflight_prompt_pair(folder: Path, *, bundle_dir: Path) -> dict:
    """Verify both portable envelopes and their exact evidence without dispatch."""
    missing = [name for name in BUNDLE_FILES if not (bundle_dir / name).is_file()]
    if missing:
        raise ValueError(
            f"Missing benchmark files in {bundle_dir}: {', '.join(missing)}. "
            "Run just sec-extraction-saved fetch-prompt-bundle first."
        )
    envelopes = []
    for name in ("span-12-control.yaml", "span-12-signed-change.yaml"):
        _, envelope = load_assessment_evaluation_configuration(folder / name)
        if envelope is None:
            raise ValueError(f"{name} requires a frozen evaluation envelope")
        envelopes.append(envelope)
    control, candidate = envelopes
    instruction_diff = validate_prompt_pair(control, candidate)
    fixtures = load_reviewed_fixtures(bundle_dir / "fixtures-span-12.yaml")
    prepared = source_document(bundle_dir / "span-12-prepared.json")
    prices = TokenPrices.model_validate(load_yaml_mapping(folder / "prices.yaml"))
    control_plan = _arm_plan(control, fixtures, prices, prepared)
    _arm_plan(candidate, fixtures, prices, prepared)
    return {
        "case_ids": list(control.case_ids),
        "envelopes": {item.envelope_id: item.content_digest for item in envelopes},
        "assessment_model": control.assessment.model_alias,
        "assessment_reasoning": control.assessment.model_settings[
            "openai_reasoning_effort"
        ],
        "review_model": control.reviewer.model_alias,
        "review_reasoning": control.reviewer.model_settings["openai_reasoning_effort"],
        "reviewer_digest": control.reviewer.content_digest,
        "instruction_diff": instruction_diff,
        "bounds": prompt_pair_bounds(control_plan.fixtures, control, prices),
        "live_grader_calibration": "pending",
    }


@click.command("prompt-preflight")
@click.option(
    "--bundle-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=DEFAULT_BUNDLE_DIR,
    show_default=True,
)
def prompt_preflight_command(bundle_dir: Path) -> None:
    """Verify the frozen signed-change prompt experiment without requests."""
    try:
        report = preflight_prompt_pair(BENCHMARKS_DIR, bundle_dir=bundle_dir)
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(yaml.safe_dump(report, sort_keys=False, allow_unicode=True))


def compare_prompt_arms(
    arms: tuple[FrozenRun, FrozenRun],
    results: tuple[dict, dict],
    pairs: list[dict],
) -> dict:
    """Verify two saved prompt arms and score their paired cases.

    Adds each case's prompt scores to ``results``, each pair's score changes
    to ``pairs`` and each arm's primary result to its summary.

    Args:
        arms: The control and candidate runs, opened for prompt comparison.
        results: Each arm's general comparison result, in the same order.
        pairs: The paired case results.

    Returns:
        The experiment's pins, bounds and changes by metric.

    Raises:
        ValueError: An arm differs from its frozen envelope or the experiment,
            the arms differ in prices, packages or code revision, or a case's
            saved audit or review request differs from its pins.
    """
    control, candidate = arms
    fixtures = control.snapshot.benchmark
    control_envelope = _saved_arm_envelope(control, fixtures)
    candidate_envelope = _saved_arm_envelope(candidate, fixtures)
    for field in ("prices", "packages", "code_revision"):
        if getattr(control.snapshot, field) != getattr(candidate.snapshot, field):
            raise ValueError(f"Prompt comparison requires matching saved {field}")
    experiment = {
        "scorer_version": PROMPT_SCORE_VERSION,
        "instruction_diff": validate_prompt_pair(control_envelope, candidate_envelope),
        "envelope_digests": {
            "control": control_envelope.content_digest,
            "candidate": candidate_envelope.content_digest,
        },
        "reviewer_digest": control_envelope.reviewer.content_digest,
        "reviewer_schema": control_envelope.reviewer.schema_version,
        "reviewer_validator": control_envelope.reviewer.validator_version,
        "bounds": prompt_pair_bounds(
            fixtures, control_envelope, control.snapshot.prices
        ),
        "live_grader_calibration": "unverified",
    }
    for arm, result in zip(arms, results, strict=True):
        for case, case_result in zip(arm.cases, result["cases"], strict=True):
            case_result["prompt_scores"] = _verified_case_scores(arm, case)
    for pair in pairs:
        pair["changes"] = compare_prompt_case_scores(
            pair["first"]["prompt_scores"], pair["second"]["prompt_scores"]
        )
    experiment["changes_by_metric"] = {
        name: dict(Counter(pair["changes"][name] for pair in pairs))
        for name in pairs[0]["changes"]
    }
    for result in results:
        outcomes = [case["prompt_scores"]["primary_pass"] for case in result["cases"]]
        result["summary"]["primary_result"] = {
            "passed": outcomes.count(True),
            "failed": outcomes.count(False),
            "unavailable": outcomes.count(None),
            "selected": len(outcomes),
        }
    return experiment


def _saved_arm_envelope(
    arm: FrozenRun, fixtures: ReviewedFixtureSet
) -> AssessmentEvaluationEnvelope:
    """Return the arm's envelope once its saved pins and requests match it."""
    snapshot = arm.snapshot
    envelope = snapshot.envelope
    if envelope is None:
        raise ValueError("Prompt comparison requires a saved prompt envelope")
    selected = select_envelope_cases(fixtures, envelope)
    if tuple(case.case_id for case in selected.cases) != tuple(
        case.case_id for case in arm.cases
    ):
        raise ValueError("Saved cases differ from the prompt envelope selection")
    budget = {
        "max_cases": envelope.max_cases,
        "max_requests": envelope.max_requests,
        "max_estimated_cost_usd": envelope.max_estimated_cost_usd,
    }
    if (
        snapshot.assessment_configuration.model_dump(mode="json")
        != envelope.assessment.model_dump(mode="json")
        or snapshot.review_configuration.model_dump(mode="json")
        != envelope.reviewer.model_dump(mode="json")
        or arm.record.configuration_digest != envelope.assessment.content_digest
        or snapshot.budget.model_dump(mode="json") != budget
    ):
        raise ValueError(
            "Saved assessment, grader or budget differs from its prompt envelope"
        )
    for case in arm.cases:
        if case.request is None or case.fixture.prepared_manifest_digest is None:
            raise ValueError(f"Case {case.case_id} lacks a pinned prepared request")
    return envelope


def _verified_case_scores(arm: FrozenRun, case: FrozenCase) -> dict:
    """Score one case once its audit and review request match the arm's pins."""
    measurement = case.measurement
    if measurement is not None:
        if measurement.assessment is not None:
            _check_audit_matches_request(arm, case)
        _check_review_request_pin(arm, case)
    return prompt_case_scores(case.fixture, measurement, case.verdict)


def _check_audit_matches_request(arm: FrozenRun, case: FrozenCase) -> None:
    measurement = case.measurement
    audit = measurement.audit if measurement else None
    request = case.request or {}
    first_message = audit.model_messages[0] if audit else {}
    parts = first_message.get("parts")
    user_prompts = (
        [
            part.get("content")
            for part in parts
            if isinstance(part, dict) and part.get("part_kind") == "user-prompt"
        ]
        if isinstance(parts, list)
        else []
    )
    matches = {
        "configuration": audit is not None
        and audit.configuration_digest
        == arm.snapshot.assessment_configuration.content_digest,
        "prepared evidence": audit is not None
        and audit.prepared_citation == request.get("prepared_input"),
        "instructions": first_message.get("instructions")
        == request.get("instructions"),
        "user prompt": user_prompts == [request.get("prompt")],
    }
    differences = [name for name, matched in matches.items() if not matched]
    if differences:
        raise ValueError(
            f"Case {case.case_id} successful assessment audit differs from its frozen request "
            f"({', '.join(differences)})"
        )


def _check_review_request_pin(arm: FrozenRun, case: FrozenCase) -> None:
    measurement = case.measurement
    if measurement is None or (case.review_request is None and not case.reviews):
        return
    reviewer = arm.snapshot.review_configuration
    if case.review_request != review_request_snapshot(measurement, reviewer) or any(
        review.record.rubric_version != reviewer.validator_version
        for review in case.reviews
    ):
        raise ValueError(
            f"Case {case.case_id} review request differs from its grader pin"
        )
