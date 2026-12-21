"""Plan a new extraction run and preflight it once before any model call."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from pydantic import JsonValue, TypeAdapter

from evaluation.sec_extraction.checkpoint import SourceDocumentSnapshot
from evaluation.sec_extraction.configuration import (
    AssessmentEvaluationEnvelope,
    review_configuration,
    select_envelope_cases,
)
from evaluation.sec_extraction.fixtures import ReviewedCase, ReviewedFixtureSet
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.review_contract import review_contract
from evaluation.sec_extraction.records import EvaluationBudget
from app.config.strict_yaml_loader import load_yaml_mapping_text
from app.services.research_jobs.question_assessment import visible_request
from app.services.research_jobs.question_assessment.agent import (
    validate_question_model_settings,
)
from app.services.research_jobs.question_assessment.citations import (
    ANSWER_FORMS,
    answer_form,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
    recover_span_input,
    saved_span_input,
)

DEFAULT_BUDGET = EvaluationBudget(
    max_cases=12, max_requests=54, max_estimated_cost_usd=0.5
)
"""Run ceilings for a new run that names neither ceilings nor an envelope."""

_PREPARED_INPUTS_SOURCE = "prepared_inputs"


@dataclass(frozen=True, kw_only=True)
class EvaluationRequest:
    """What a caller asks to run, before any check.

    Attributes:
        fixtures: The full reviewed benchmark; the plan selects its cases.
        assessment: The assessment configuration to measure.
        prices: Model-bound token prices for both stages.
        envelope: A frozen envelope that pins cases, reviewer and ceilings.
        case_ids: Cases to run, in benchmark order. Not allowed with an envelope.
        max_cases: Case ceiling; None means the envelope's or the default.
        max_requests: Request ceiling; None means the envelope's or the default.
        max_estimated_cost_usd: Cost ceiling; None means the envelope's or the
            default.
        prepared_inputs: Prepared span inputs held in memory, keyed by case ID.
        prepared_source: A prepared-inputs file that must hold exactly the
            selected evidence cases. The plan records it as a source document.
        source_documents: Source texts to freeze with the run.
    """

    fixtures: ReviewedFixtureSet
    assessment: AssessmentConfiguration
    prices: TokenPrices
    envelope: AssessmentEvaluationEnvelope | None = None
    case_ids: tuple[str, ...] = ()
    max_cases: int | None = None
    max_requests: int | None = None
    max_estimated_cost_usd: float | None = None
    prepared_inputs: Mapping[str, PreparedCitationInput] | None = None
    prepared_source: SourceDocumentSnapshot | None = None
    source_documents: Mapping[str, SourceDocumentSnapshot] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class EvaluationPlan:
    """A new run that has passed preflight. Build it only with `plan_evaluation`.

    Attributes:
        fixtures: The selected cases, in run order.
        assessment: The assessment configuration to measure.
        reviewer: The grader for every measured case.
        prices: Prices that match both configured models.
        budget: The run ceilings the worst case fits within.
        prepared_inputs: Verified prepared span inputs for every evidence case.
        envelope: The frozen envelope the run follows, if any.
        source_documents: Source texts to freeze with the run.
    """

    fixtures: ReviewedFixtureSet
    assessment: AssessmentConfiguration
    reviewer: ModelConfiguration
    prices: TokenPrices
    budget: EvaluationBudget
    prepared_inputs: Mapping[str, PreparedCitationInput]
    envelope: AssessmentEvaluationEnvelope | None
    source_documents: Mapping[str, SourceDocumentSnapshot]


def plan_evaluation(request: EvaluationRequest) -> EvaluationPlan:
    """Select the run's cases, verify its inputs and preflight its worst case.

    Raises:
        ValueError: The request conflicts with its envelope, names unknown
            cases, lacks verified prepared inputs, or fails preflight.
    """
    _require_envelope_agreement(request)
    fixtures = _select_cases(request)
    prepared_inputs, source_documents = _verified_inputs(request, fixtures)
    plan = EvaluationPlan(
        fixtures=fixtures,
        assessment=request.assessment,
        reviewer=(
            request.envelope.reviewer
            if request.envelope is not None
            else review_configuration(request.assessment)
        ),
        prices=request.prices,
        budget=_requested_budget(request),
        prepared_inputs=prepared_inputs,
        envelope=request.envelope,
        source_documents=source_documents,
    )
    _preflight(plan)
    return plan


def source_document(path: Path) -> SourceDocumentSnapshot:
    """Freeze a readable source with its content hash, not just its path."""
    content = path.read_bytes()
    return SourceDocumentSnapshot(
        path=str(path), sha256=sha256(content).hexdigest(), text=content.decode("utf-8")
    )


def _require_envelope_agreement(request: EvaluationRequest) -> None:
    envelope = request.envelope
    if envelope is None:
        return
    if request.assessment != envelope.assessment:
        raise ValueError("Evaluation assessment differs from the frozen envelope")
    if request.case_ids:
        raise ValueError("Envelope pins case selection; omit case IDs")
    ceilings = (
        (request.max_cases, envelope.max_cases),
        (request.max_requests, envelope.max_requests),
        (request.max_estimated_cost_usd, envelope.max_estimated_cost_usd),
    )
    if any(asked is not None and asked != pinned for asked, pinned in ceilings):
        raise ValueError("Evaluation ceilings differ from the frozen envelope")


def _select_cases(request: EvaluationRequest) -> ReviewedFixtureSet:
    """Return the envelope's cases in its order, or the named cases in benchmark order."""
    fixtures = request.fixtures
    if request.envelope is not None:
        return select_envelope_cases(fixtures, request.envelope)
    if not request.case_ids:
        return fixtures
    unknown = set(request.case_ids) - {case.case_id for case in fixtures.cases}
    if unknown:
        raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
    selected = tuple(
        case for case in fixtures.cases if case.case_id in request.case_ids
    )
    return fixtures.model_copy(update={"cases": selected})


def _verified_inputs(
    request: EvaluationRequest, fixtures: ReviewedFixtureSet
) -> tuple[Mapping[str, PreparedCitationInput], Mapping[str, SourceDocumentSnapshot]]:
    """Verify each evidence case's prepared input once and freeze the sources.

    The copies are frozen so a caller cannot change them after the run
    checkpoint and before provider dispatch.
    """
    sources = dict(request.source_documents)
    if request.prepared_source is not None:
        if request.prepared_inputs is not None:
            raise ValueError("Supply prepared inputs in memory or as a file, not both")
        if request.assessment.schema_version not in ANSWER_FORMS:
            raise ValueError(
                "--prepared-inputs requires a span assessment configuration"
            )
        prepared = _recover_prepared_source(fixtures, request.prepared_source)
        sources[_PREPARED_INPUTS_SOURCE] = request.prepared_source
    else:
        prepared = {
            case.case_id: prepared_case_input(case, request.prepared_inputs)
            for case in fixtures.cases
            if case.evidence
        }
    return MappingProxyType(prepared), MappingProxyType(sources)


def _recover_prepared_source(
    fixtures: ReviewedFixtureSet, snapshot: SourceDocumentSnapshot
) -> dict[str, PreparedCitationInput]:
    """Recover exactly the selected evidence cases from a prepared-inputs file."""
    cases = {case.case_id: case for case in fixtures.cases if case.evidence}
    saved = load_yaml_mapping_text(snapshot.text)
    unknown = saved.keys() - cases.keys()
    if unknown:
        raise ValueError(f"Unknown prepared case IDs: {sorted(map(str, unknown))}")
    missing = cases.keys() - saved.keys()
    if missing:
        raise ValueError(f"Missing prepared case IDs: {sorted(missing)}")
    return {
        case_id: recover_prepared_case_input(case, saved[case_id])
        for case_id, case in cases.items()
    }


def recover_prepared_case_input(
    case: ReviewedCase, snapshot: object
) -> PreparedCitationInput:
    """Recover a portable manifest and verify it against this case's input and pin."""
    try:
        return recover_span_input(
            TypeAdapter(dict[str, JsonValue]).validate_python(snapshot),
            case.question_input(),
            manifest_digest=case.prepared_manifest_digest,
        )
    except ValueError as error:
        raise ValueError(f"Case {case.case_id}: {error}") from error


def prepared_case_input(
    case: ReviewedCase,
    prepared_inputs: Mapping[str, PreparedCitationInput] | None,
) -> PreparedCitationInput:
    """Verify a caller-supplied prepared span input before any provider work."""
    if prepared_inputs is None or case.case_id not in prepared_inputs:
        raise ValueError(
            f"Case {case.case_id} requires a verified prepared HTML span manifest; "
            "supply it with --prepared-inputs"
        )
    return recover_prepared_case_input(
        case, saved_span_input(prepared_inputs[case.case_id])
    )


def _requested_budget(request: EvaluationRequest) -> EvaluationBudget:
    """Resolve the ceilings unvalidated; preflight checks each against its worst case."""
    pinned = request.envelope or DEFAULT_BUDGET
    return EvaluationBudget.model_construct(
        max_cases=_first_set(request.max_cases, pinned.max_cases),
        max_requests=_first_set(request.max_requests, pinned.max_requests),
        max_estimated_cost_usd=_first_set(
            request.max_estimated_cost_usd, pinned.max_estimated_cost_usd
        ),
    )


def _first_set[T](asked: T | None, pinned: T) -> T:
    return pinned if asked is None else asked


def _preflight(plan: EvaluationPlan) -> None:
    """Reject the full assessment and review worst case before either stage runs.

    This is the only caller of the citation, settings, price and bounds checks
    for a new run.
    """
    answer_form(plan.assessment)
    validate_question_model_settings(plan.assessment)
    review_contract(plan.reviewer).require_grader()
    validate_question_model_settings(plan.reviewer)
    _require_case_count(plan)
    _require_request_sizes(plan)
    _require_finite_cost_ceiling(plan.budget)
    plan.prices.validate_model(plan.assessment)
    plan.prices.validate_model(plan.reviewer)
    _require_worst_case_within_ceilings(plan)
    _require_budget_record(plan.budget)


def _require_case_count(plan: EvaluationPlan) -> None:
    if not plan.fixtures.cases or len(plan.fixtures.cases) > plan.budget.max_cases:
        raise ValueError("Fixture count exceeds the explicitly bounded check")


def _require_request_sizes(plan: EvaluationPlan) -> None:
    limit = plan.assessment.execution_limits.max_input_bytes
    for case in plan.fixtures.cases:
        if not case.evidence:
            continue
        request = visible_request.model_visible_request(
            context=case.question_input().context,
            configuration=plan.assessment,
            prepared=plan.prepared_inputs[case.case_id],
        )
        if request.byte_size > limit:
            raise ValueError(
                f"Question input for {case.case_id} is {request.byte_size} bytes; "
                "the pinned input byte limit would reject it"
            )


def _require_finite_cost_ceiling(budget: EvaluationBudget) -> None:
    ceiling = budget.max_estimated_cost_usd
    if not math.isfinite(ceiling) or ceiling < 0:
        raise ValueError("Cost ceiling must be finite and nonnegative")


def _require_budget_record(budget: EvaluationBudget) -> None:
    """Reject ceilings the saved budget cannot hold, such as a fractional count."""
    EvaluationBudget.model_validate(budget.model_dump())


def _require_worst_case_within_ceilings(plan: EvaluationPlan) -> None:
    # Each capability spends these allowances across ALL attempts in an invocation.
    stages = (
        (sum(bool(case.evidence) for case in plan.fixtures.cases), plan.assessment),
        (len(plan.fixtures.cases), plan.reviewer),
    )
    requests = sum(
        count * stage.execution_limits.max_requests for count, stage in stages
    )
    if requests > plan.budget.max_requests:
        raise ValueError("Worst-case requests exceed the check request ceiling")
    maximum_cost = sum(
        count * plan.prices.allowance_cost(stage.execution_limits)
        for count, stage in stages
    )
    if maximum_cost > plan.budget.max_estimated_cost_usd:
        raise ValueError("Worst-case token cost exceeds the check cost ceiling")
