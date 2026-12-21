"""Evaluation-only snapshots for assessment and bounded semantic review."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.contract_types import NonBlankText, canonical_content_digest
from evaluation.sec_extraction.fixtures import (
    ReviewedFixtureSet,
)
from evaluation.sec_extraction.review_contract import FINDING_REVIEW, review_contract
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
    QuestionExecutionLimits,
)
from app.config.strict_yaml_loader import load_yaml_mapping
from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration as registered_configuration,
)


EVALUATION_MODEL_ID = "gpt-6-luna"


class AssessmentEvaluationEnvelope(BaseModel):
    """Freeze one selected benchmark, assessment, reviewer, and run ceiling."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    envelope_id: NonBlankText
    version: NonBlankText
    benchmark_id: NonBlankText
    benchmark_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    case_ids: tuple[NonBlankText, ...]
    assessment: AssessmentConfiguration
    reviewer: ModelConfiguration
    max_cases: int = Field(gt=0, strict=True)
    max_requests: int = Field(gt=0, strict=True)
    max_estimated_cost_usd: float = Field(ge=0, allow_inf_nan=False)
    content_digest: str = ""

    @model_validator(mode="after")
    def validate_snapshot(self) -> "AssessmentEvaluationEnvelope":
        """Verify case selection, the reviewer version, and the envelope digest."""
        if not self.case_ids or len(set(self.case_ids)) != len(self.case_ids):
            raise ValueError("Evaluation case IDs must be nonempty and unique")
        if len(self.case_ids) > self.max_cases:
            raise ValueError("Selected cases exceed the frozen case ceiling")
        review_contract(self.reviewer)
        digest = canonical_content_digest(self)
        if self.content_digest and self.content_digest != digest:
            raise ValueError("Evaluation envelope digest does not match content")
        object.__setattr__(self, "content_digest", digest)
        return self


def load_assessment_evaluation_configuration(
    path: Path,
) -> tuple[AssessmentConfiguration, AssessmentEvaluationEnvelope | None]:
    """Load a frozen envelope or an explicitly pinned legacy assessment file."""
    snapshot = load_yaml_mapping(path)
    if "assessment" in snapshot:
        envelope = AssessmentEvaluationEnvelope.model_validate(snapshot)
        return envelope.assessment, envelope
    return AssessmentConfiguration.model_validate(snapshot), None


def select_envelope_cases(
    fixtures: ReviewedFixtureSet,
    envelope: AssessmentEvaluationEnvelope,
) -> ReviewedFixtureSet:
    """Verify the full frozen benchmark, then select cases in envelope order."""
    if fixtures.fixture_id != envelope.benchmark_id:
        raise ValueError("Envelope benchmark differs from selected fixtures")
    if fixtures.digest != envelope.benchmark_digest:
        raise ValueError("Envelope benchmark digest differs from fixtures")
    available = {case.case_id: case for case in fixtures.cases}
    unknown = set(envelope.case_ids) - available.keys()
    if unknown:
        raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
    return fixtures.model_copy(
        update={"cases": tuple(available[case_id] for case_id in envelope.case_ids)}
    )


def candidate_configuration() -> AssessmentConfiguration:
    """Validate a fresh Luna snapshot with the existing question execution policy."""
    snapshot = registered_configuration().model_dump(exclude={"content_digest"})
    snapshot["execution_limits"]["max_output_tokens"] = 6_000
    snapshot.update(
        configuration_id="sec-extraction-span-ids",
        model_alias=EVALUATION_MODEL_ID,
        resolved_model_identity=EVALUATION_MODEL_ID,
        provider_route="litellm/openai",
        model_settings={
            "openai_reasoning_effort": "low",
            "openai_send_reasoning_ids": False,
            "openai_service_tier": "default",
        },
    )
    return AssessmentConfiguration.model_validate(snapshot)


def review_configuration(assessment: AssessmentConfiguration) -> ModelConfiguration:
    """Pin the v2 finding review to the measured route with explicit allowances."""
    snapshot = assessment.model_dump(exclude={"content_digest"})
    snapshot.update(
        configuration_id="sec-extraction-review",
        version=FINDING_REVIEW.version,
        prompt="Review this saved assessment using the supplied evidence and rubric.",
        instructions=FINDING_REVIEW.require_grader().instructions,
        schema_version=FINDING_REVIEW.schema_version,
        validator_version=FINDING_REVIEW.validator_version,
        execution_limits=QuestionExecutionLimits(
            max_requests=3,
            max_input_tokens=16_000,
            max_output_tokens=4_000,
            max_batch_requests=1_000,
            max_batch_input_tokens=4_000_000,
            max_batch_output_tokens=1_000_000,
            max_input_bytes=262_144,
            max_output_bytes=32_768,
            provider_retries=1,
            output_retries=1,
            timeout_seconds=90,
            max_concurrency=1,
        ).model_dump(),
    )
    snapshot.pop("citation", None)
    snapshot.pop("output_schema", None)
    return ModelConfiguration.model_validate(snapshot)
