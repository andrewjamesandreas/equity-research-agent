"""Compare detached assessment runs without provider calls or saved-record writes."""

from collections import Counter
from typing import Literal

from evaluation.sec_extraction import prompt_experiment
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation
from evaluation.sec_extraction.pricing import ReportedUsage
from evaluation.sec_extraction.records import CaseReview
from evaluation.sec_extraction.frozen_run import (
    FrozenCase,
    FrozenRun,
    open_frozen_run,
)

ComparisonMode = Literal["paired", "non_paired", "prompt_only"]

_PREPARATION_ERRORS = frozenset(
    {"SpanPreparationError", "SpanManifestPreparationError", "PreparationError"}
)
_INVALID_ID_CODES = frozenset(
    {
        "unknown_span",
        "unknown_span_id",
        "foreign_span",
        "foreign_span_id",
        "unknown_evidence",
    }
)
_CONFIGURATION_FIELDS = (
    "assessment_configuration",
    "review_configuration",
    "prices",
    "budget",
    "packages",
)
_LIMITATIONS = [
    "Citation location validity does not establish semantic support.",
    "Missing usage, timing and preparation measurements remain unknown.",
    "Saved semantic verdicts are reads, not new independent review.",
    "Smoke case scores do not establish 104-question or whole-job reliability.",
    "Issuer/form groups can overlap and must not be added together.",
]


def compare_saved_runs(
    first: SavedAssessmentEvaluation,
    second: SavedAssessmentEvaluation,
    *,
    mode: ComparisonMode = "paired",
) -> dict:
    """Compare saved outcomes, rejecting unlike frozen benchmarks by default.

    Raises:
        ValueError: The mode is unknown, a run is corrupt or a review
            calibration, or paired runs have different frozen inputs. Prompt
            comparison also rejects arms outside the frozen experiment.
    """
    if mode not in {"paired", "non_paired", "prompt_only"}:
        raise ValueError("Unknown comparison mode")
    purpose = "prompt_compare" if mode == "prompt_only" else "compare"
    runs = (
        open_frozen_run(first, purpose=purpose),
        open_frozen_run(second, purpose=purpose),
    )
    mismatches = _identity_mismatches(*runs)
    if mismatches and mode != "non_paired":
        raise ValueError(
            f"Paired comparison requires identical frozen inputs: {', '.join(mismatches)}"
        )
    results = (_run_result(runs[0]), _run_result(runs[1]))
    pairs = (
        [
            {"case_id": a["case_id"], "first": a, "second": b}
            for a, b in zip(results[0]["cases"], results[1]["cases"], strict=True)
        ]
        if mode != "non_paired"
        else []
    )
    experiment = (
        prompt_experiment.compare_prompt_arms(runs, results, pairs)
        if mode == "prompt_only"
        else None
    )
    return {
        "mode": mode,
        "compatible": not mismatches,
        "compatibility_mismatches": mismatches,
        "configuration_differences": _configuration_differences(*runs),
        "paired_denominator": len(first.cases) if mode != "non_paired" else None,
        "pairs": pairs,
        **({"prompt_experiment": experiment} if experiment is not None else {}),
        "runs": list(results),
        "limitations": list(_LIMITATIONS),
    }


def _frozen_identity(run: FrozenRun) -> dict:
    """Return the inputs paired runs must share.

    Configuration and prices are experiment settings, not benchmark identities.
    """
    return {
        "benchmark_id": run.snapshot.benchmark.fixture_id,
        "benchmark_digest": run.record.benchmark_digest,
        "benchmark": run.snapshot.benchmark.model_dump(mode="json"),
        "source_hashes": run.snapshot.benchmark_source_hashes(),
        "method_version": run.record.method_version,
    }


def _identity_mismatches(first: FrozenRun, second: FrozenRun) -> list[str]:
    left, right = _frozen_identity(first), _frozen_identity(second)
    return [key for key in left if left[key] != right[key]]


def _configuration_differences(first: FrozenRun, second: FrozenRun) -> dict:
    left = first.snapshot.model_dump(mode="json")
    right = second.snapshot.model_dump(mode="json")
    return {
        key: {"first": left[key], "second": right[key]}
        for key in _CONFIGURATION_FIELDS
        if left[key] != right[key]
    }


def _run_result(run: FrozenRun) -> dict:
    cases = [_case_result(run, case) for case in run.cases]
    groups = {}
    for field in ("issuers", "forms"):
        groups[field] = {
            value: _summary([case for case in cases if value in case[field]])
            for value in sorted({value for case in cases for value in case[field]})
        }
    return {
        "run_id": str(run.record.id),
        "status": run.record.status,
        "summary": _summary(cases),
        "breakdown": groups,
        "cases": cases,
    }


def _case_result(run: FrozenRun, case: FrozenCase) -> dict:
    """Report one case's outcome, mechanics, semantic review and cost."""
    verdict = _verified_verdict(run, case)
    mechanics, cost_time = _attempt_metrics(run, case)
    return {
        "case_id": case.case_id,
        **_source_groups(case),
        **_execution_outcome(case),
        "reviewer_failures": sum(
            review.execution.failure is not None for review in case.reviews
        ),
        "reviewed": verdict is not None,
        **_status_outcome(case),
        "mechanics": {**mechanics, **_correction_mechanics(case)},
        **(
            {"finding_and_answer": verdict.finding_and_answer.model_dump(mode="json")}
            if verdict is not None and verdict.finding_and_answer is not None
            else {}
        ),
        "semantic": _semantic_result(case, verdict),
        "cost_time": {**cost_time, **_elapsed_and_size(case)},
    }


def _verified_verdict(run: FrozenRun, case: FrozenCase) -> CaseReview | None:
    """Return the latest verdict once it matches the output and reviewer pin."""
    verdict = case.verdict
    if verdict is None:
        return None
    measurement = case.measurement
    if measurement is None or measurement.assessment is None:
        raise ValueError(f"Case {case.case_id} review has no saved assessment")
    reviewer = run.snapshot.review_configuration
    if any(
        review.record.rubric_version != reviewer.validator_version
        for review in case.reviews
    ):
        raise ValueError(f"Case {case.case_id} review rubric differs from its pin")
    verdict.validate_measured_output(measurement, configuration=reviewer)
    return verdict


def _source_groups(case: FrozenCase) -> dict:
    sources = [item.source for item in case.input.evidence]
    return {
        "issuers": sorted({source.cik for source in sources}) or ["unknown"],
        "forms": sorted({source.form_type for source in sources}) or ["unknown"],
    }


def _execution_outcome(case: FrozenCase) -> dict:
    measurement = case.measurement
    if measurement is None:
        return {
            "outcome": "unmeasured",
            "failure_type": None,
            "failure_detail": None,
            "preparation_failure": None,
        }
    failure = measurement.failure
    return {
        "outcome": "execution_failure" if failure else "completed",
        "failure_type": failure.failure_type if failure else None,
        "failure_detail": failure.message if failure else None,
        "preparation_failure": failure.error_type in _PREPARATION_ERRORS
        if failure
        else False,
    }


def _status_outcome(case: FrozenCase) -> dict:
    assessment = case.measurement.assessment if case.measurement else None
    expected = case.fixture.expected_status
    return {
        "abstained": assessment.status == "insufficient_evidence"
        if assessment
        else None,
        "status": assessment.status if assessment else None,
        "expected_status": expected,
        "status_correct": assessment.status == expected if assessment else None,
    }


def _correction_mechanics(case: FrozenCase) -> dict:
    measurement = case.measurement
    assessment = measurement.assessment if measurement else None
    diagnostic = (measurement.audit or measurement.failure) if measurement else None
    corrections = diagnostic.output_retry_count if diagnostic else None
    return {
        "corrections": corrections,
        "accepted": assessment is not None,
        "valid_original_ranges": len(assessment.passages)
        if assessment is not None
        else None,
        "corrected_success": assessment is not None and corrections > 0
        if corrections is not None
        else None,
    }


def _semantic_result(case: FrozenCase, verdict: CaseReview | None) -> dict:
    claim_graded = verdict is not None and verdict.finding_and_answer is None
    return {
        "supported_claims": sum(claim.supported for claim in verdict.claims)
        if verdict and claim_graded
        else None,
        "claims": len(verdict.claims) if verdict and claim_graded else None,
        "qualifiers_preserved": sum(verdict.qualifiers_preserved.values())
        if verdict
        else None,
        "qualifiers": len(case.fixture.required_qualifiers),
        "gaps_identified": sum(verdict.gaps_identified.values()) if verdict else None,
        "gaps": len(case.fixture.material_gaps),
    }


def _elapsed_and_size(case: FrozenCase) -> dict:
    measurement = case.measurement
    executions = [review.execution for review in case.reviews]
    failure = measurement.failure if measurement else None
    source_bytes = sum(
        len(item.source.content.encode()) for item in case.input.evidence
    )
    request = case.request
    visible_bytes = len(request["prompt"].encode()) if request is not None else 0
    return {
        "assessment_elapsed_ms": measurement.elapsed_ms if measurement else None,
        "review_output_retries": sum(
            execution.output_retry_count for execution in executions
        )
        if executions
        else None,
        "review_elapsed_ms": sum(execution.elapsed_ms for execution in executions)
        if executions
        else None,
        "total_elapsed_ms": measurement.elapsed_ms
        + sum(execution.elapsed_ms for execution in executions)
        if measurement is not None and (executions or failure)
        else None,
        "preparation_ms": None,
        "original_evidence_bytes": source_bytes,
        "rendered_prompt_bytes": visible_bytes if request is not None else None,
        "prompt_overhead_bytes": visible_bytes - source_bytes
        if request is not None
        else None,
    }


def _attempt_metrics(run: FrozenRun, case: FrozenCase) -> tuple[dict, dict]:
    phases_with_work = {item.record.phase for item in case.attempts}
    measurement = case.measurement
    missing_invocations = int(
        measurement is not None
        and (measurement.assessment is not None or measurement.failure is not None)
        and bool(case.input.evidence)
        and "assessment" not in phases_with_work
    )
    missing_invocations += int(bool(case.reviews) and "review" not in phases_with_work)
    known = [item.attempt for item in case.attempts if item.attempt is not None]
    unknown = len(case.attempts) - len(known)
    issue_counts: Counter[str] = Counter()
    first_response_valid = None
    assessment_responses = 0
    for item in case.phase_attempts("assessment"):
        attempt = item.attempt
        if attempt is None or attempt.outcome != "response":
            continue
        observation = attempt.structured_response
        if assessment_responses == 0 and observation is not None:
            first_response_valid = (
                observation.issue_type is None
                if observation.arguments is not None
                and not observation.arguments_truncated
                else None
            )
        assessment_responses += 1
        if observation is not None and observation.issue_type is not None:
            issue_counts[observation.issue_code or observation.issue_type] += 1
    prices = run.snapshot.prices
    usage = {"input_tokens": 0, "output_tokens": 0}
    unknown_usage = unknown
    known_cost = 0.0
    for attempt in known:
        reported = ReportedUsage.of(attempt)
        usage["input_tokens"] += reported.input_tokens or 0
        usage["output_tokens"] += reported.output_tokens or 0
        known_cost += prices.attempt_cost(attempt)
        unknown_usage += not reported.complete
    return (
        {
            "first_response_valid": first_response_valid,
            "assessment_responses": assessment_responses,
            "rejections": dict(issue_counts),
            "ambiguity": issue_counts["ambiguous_excerpt"],
            "invalid_ids": sum(
                count
                for code, count in issue_counts.items()
                if code in _INVALID_ID_CODES
            ),
            "rejected_responses": sum(issue_counts.values()),
        },
        {
            "recorded_request_slots": len(case.attempts),
            "request_count_complete": not (unknown or missing_invocations),
            "usage_complete": not (unknown_usage or missing_invocations),
            "timing_complete": not (unknown or missing_invocations),
            "observed_requests": len(known),
            "unknown_dispatch_slots": unknown,
            "unrecorded_invocations": missing_invocations,
            "provider_retries": sum(
                attempt.provider_retry_number > 0 for attempt in known
            ),
            "known_input_tokens": usage["input_tokens"],
            "known_output_tokens": usage["output_tokens"],
            "unknown_usage_requests": unknown_usage,
            "known_cost_usd": known_cost,
            "estimated_cost_usd": known_cost
            if not (unknown_usage or missing_invocations)
            else None,
            "known_admission_wait_ms": sum(
                attempt.provider_capacity_wait_ms for attempt in known
            ),
            "known_provider_latency_ms": sum(
                attempt.provider_latency_ms for attempt in known
            ),
            "unknown_timing_requests": unknown,
        },
    )


def _summary(cases: list[dict]) -> dict:
    result = {
        "selected_cases": len(cases),
        "completed": sum(case["outcome"] == "completed" for case in cases),
        "execution_failures": sum(
            case["outcome"] == "execution_failure" for case in cases
        ),
        "unmeasured": sum(case["outcome"] == "unmeasured" for case in cases),
        "preparation_failures": sum(
            case["preparation_failure"] is True for case in cases
        ),
        "unknown_preparation_outcomes": sum(
            case["preparation_failure"] is None for case in cases
        ),
        "reviewed": sum(case["reviewed"] for case in cases),
        "reviewer_failures": sum(case["reviewer_failures"] for case in cases),
        "abstentions": sum(case["abstained"] is True for case in cases),
        "incorrect_status": sum(case["status_correct"] is False for case in cases),
        "unknown_status": sum(case["status_correct"] is None for case in cases),
    }
    for category in ("mechanics", "semantic", "cost_time"):
        values = {}
        keys = set().union(*(case[category].keys() for case in cases))
        for key in sorted(keys - {"rejections"}):
            observed = [
                case[category][key] for case in cases if case[category][key] is not None
            ]
            values[key] = {
                "known_sum": sum(observed),
                "known_cases": len(observed),
                "unknown_cases": len(cases) - len(observed),
            }
        if category == "mechanics":
            counts: Counter[str] = Counter()
            for case in cases:
                counts.update(case[category]["rejections"])
            values["rejections"] = dict(counts)
        result[category] = values
    return result
