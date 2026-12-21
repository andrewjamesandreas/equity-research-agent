"""Re-resolve saved visible responses without provider calls or current defaults."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.contract_types import canonical_content_digest
from app.services.research_jobs.question_assessment.citations import (
    CitationValidationError,
    resolve_question_assessment,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
    assess_empty_evidence,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
)
from evaluation.sec_extraction.checkpoint import AssessmentEvaluationCheckpoint
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation
from evaluation.sec_extraction.frozen_run import (
    FrozenAttempt,
    FrozenCase,
    FrozenRunError,
    open_frozen_run,
)


@dataclass(frozen=True)
class ReplayedCase:
    case_id: str
    input_digest: str
    snapshot: dict


def replay_saved_responses(
    saved: SavedAssessmentEvaluation,
) -> tuple[ReplayedCase, ...]:
    """Validate saved prerequisites and resolve each captured assessment response.

    Missing or partial capture fails the operation before a replay record is written.
    Invalid complete proposals are replay outcomes, not missing prerequisites.

    Raises:
        FrozenRunError: The run is corrupt or lacks a replay prerequisite,
            such as a complete committed response for every evidence case.
    """
    run = open_frozen_run(saved, purpose="replay")
    return tuple(_replayed_case(case) for case in run.cases)


def _replayed_case(case: FrozenCase) -> ReplayedCase:
    if case.input.evidence:
        result: dict = {"responses": _replayed_responses(case)}
    else:
        result = {
            "deterministic_assessment": assess_empty_evidence(case.input).model_dump(
                mode="json"
            ),
            "responses": [],
        }
    record = case.record
    result["source_case_digest"] = canonical_content_digest(record.snapshot)
    result["source_case_id"] = str(record.id)
    result["source_output_digest"] = record.output_digest
    result["saved_review_ids"] = [str(review.record.id) for review in case.reviews]
    result["semantic_review"] = (
        "Saved verdict references only; no independent review was run."
    )
    return ReplayedCase(case.case_id, record.input_digest, result)


def _replayed_responses(case: FrozenCase) -> list[dict]:
    attempts = case.phase_attempts("assessment")
    if not attempts:
        raise FrozenRunError(
            missing=(f"Case {case.case_id} committed assessment attempts are missing",)
        )
    if case.prepared is None:
        raise FrozenRunError(missing=(f"Case {case.case_id} request is unverified",))
    return [_replayed_response(case, case.prepared, item) for item in attempts]


def _replayed_response(
    case: FrozenCase, prepared: PreparedCitationInput, item: FrozenAttempt
) -> dict:
    """Resolve one captured response with the case's retained citation policy."""
    attempt, observation = item.attempt, item.observation
    if attempt is None or observation is None:
        raise FrozenRunError(
            missing=(f"Case {case.case_id} has unknown provider work",)
        )
    if attempt.outcome != "response":
        return {"attempt_id": str(attempt.attempt_id), "outcome": attempt.outcome}
    capture = attempt.structured_response
    if (
        capture is None
        or capture.arguments is None
        or capture.arguments_truncated
        or capture.feedback_truncated
    ):
        raise FrozenRunError(
            missing=(
                f"Case {case.case_id} complete structured response is missing or truncated",
            )
        )
    if capture.output_tool_call_count != 1:
        return {
            "attempt_id": str(attempt.attempt_id),
            "outcome": "schema_rejected",
            "issue_code": "output_tool_call_count",
        }
    return {
        "attempt_id": str(attempt.attempt_id),
        "capture_digest": canonical_content_digest(observation),
        **_resolved_outcome(case.input, prepared, capture.arguments),
    }


def _resolved_outcome(
    question_input: QuestionAssessmentInput,
    prepared: PreparedCitationInput,
    arguments: str,
) -> dict:
    try:
        proposal = ProposedSpanQuestionAssessment.model_validate_json(arguments)
    except ValidationError:
        return {"outcome": "schema_rejected", "issue_code": "schema"}
    try:
        assessment = resolve_question_assessment(
            question_input=question_input, proposal=proposal, prepared=prepared
        )
    except CitationValidationError as exc:
        return {"outcome": "citation_rejected", "issue_code": exc.code}
    return {"outcome": "accepted", "assessment": assessment.model_dump(mode="json")}


async def replay_run(
    run_id: UUID, sessions: Callable[[], AbstractAsyncContextManager[AsyncSession]]
) -> UUID:
    """Store a separate terminal replay with provenance; never mutate its parent."""
    checkpoint = AssessmentEvaluationCheckpoint(sessions)
    saved = await checkpoint.load(run_id)
    if saved is None:
        raise ValueError(f"Assessment evaluation run {run_id} was not found")
    cases = replay_saved_responses(saved)
    async with checkpoint.write("replay") as repository:
        replay_id = await repository.create_run(
            configuration_id=saved.run.configuration_id,
            configuration_version=saved.run.configuration_version,
            configuration_digest=saved.run.configuration_digest,
            benchmark_id=saved.run.benchmark_id,
            benchmark_digest=saved.run.benchmark_digest,
            method_version="citation-replay/v1",
            method_description="No-call resolution of saved visible responses with retained citation policies.",
            parent_run_id=run_id,
            snapshot={
                "source_run_id": str(run_id),
                "source_snapshot_digest": canonical_content_digest(saved.run.snapshot),
                "runtime_packages": saved.run.snapshot["packages"],
                "provider_calls": 0,
            },
            cases=tuple(
                (case.case_id, case.input_digest, {"replay": case.snapshot})
                for case in cases
            ),
        )
        for case in cases:
            await repository.save_case(
                replay_id,
                case.case_id,
                output_digest=canonical_content_digest(case.snapshot),
                snapshot=case.snapshot,
                attempts=(),
                failed=False,
            )
        await repository.save_summary(
            replay_id,
            {"provider_calls": 0, "replayed_cases": len(cases)},
            complete=True,
        )
    return replay_id
