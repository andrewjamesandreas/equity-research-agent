"""Detached memo runs, validated publications and bounded diagnostics."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

from app.domain import financial_analysis_sets
from app.domain.contract_types import NonBlankText
from app.services.research_jobs.question_assessment import contracts
from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
)
from app.services.research_jobs.research_memo.output import (
    ResearchMemoOutput,
    within_output_cap,
)
from app.services.research_jobs.research_memo.inputs import MemoInput


MemoFailureType = Literal[
    "provider_failure",
    "invalid_output",
    "input_too_large",
    "output_too_large",
    "budget_exhausted",
    "timeout",
    "cancelled",
    "publication_failure",
]


class ResearchMemoFailure(BaseModel):
    """Bounded terminal memo diagnostics; recording one fails the job unless cancelled."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    failure_type: MemoFailureType
    error_type: NonBlankText = Field(max_length=200)
    message: NonBlankText = Field(max_length=2000)
    occurred_at: AwareDatetime

    @classmethod
    def from_error(
        cls, failure_type: MemoFailureType, error: BaseException, message: str
    ) -> Self:
        """Stamp the error type name and a safe message, cut to the field caps."""
        return cls(
            failure_type=failure_type,
            error_type=type(error).__name__[:200],
            message=message[:2000],
            occurred_at=datetime.now(timezone.utc),
        )


class MemoExecutionDiagnostics(BaseModel):
    """Memo-owned invocation timing and known usage; legacy attempts may lack it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    started_at: AwareDatetime
    completed_at: AwareDatetime
    model_usage: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_timing(self) -> "MemoExecutionDiagnostics":
        """Reject corrupt retained invocation timing."""
        if self.completed_at < self.started_at:
            raise ValueError("Memo execution completion precedes its start")
        return self


@dataclass(frozen=True)
class MemoPublication:
    """Memo output validated against a run's pins, with its citation provenance.

    Construction checks the references, any charts and the byte limit, so no
    caller can publish or recover unchecked output. Prose citations keep their
    order; a chart-only financial source follows them once, in chart order.

    Raises:
        ValueError: The pinned input and configuration do not permit the output.
    """

    inputs: MemoInput
    configuration: MemoConfiguration
    output: ResearchMemoOutput
    cited_passages: tuple[contracts.CitedPassage, ...] = field(init=False)
    cited_financial_evidence: tuple[
        financial_analysis_sets.FinancialEvidenceReference, ...
    ] = field(init=False)

    @classmethod
    def for_run(cls, run: "SavedResearchMemoRun", output: ResearchMemoOutput) -> Self:
        """Validate output against the selected run's original pins."""
        return cls(run.inputs, run.configuration, output)

    def __post_init__(self) -> None:
        output = ResearchMemoOutput.model_validate(self.output.model_dump())
        charts_enabled = self.configuration.financial_chart_version == "memo-charts/v1"
        if output.charts and not charts_enabled:
            raise ValueError("The saved memo configuration does not permit charts")
        references = self.inputs.check_references(
            output, validator_version=self.configuration.validator_version
        )
        financial_evidence = self.inputs.cited_financial_evidence(
            output, references.cited_financial_ids, charts_enabled=charts_enabled
        )
        if not within_output_cap(
            output, self.configuration.execution_limits.max_output_bytes
        ):
            raise ValueError("Memo output exceeds the pinned byte limit")
        passages = tuple(
            self.inputs.allowed_passages[item] for item in references.cited_passage_ids
        )
        object.__setattr__(self, "output", output)
        object.__setattr__(self, "cited_passages", passages)
        object.__setattr__(self, "cited_financial_evidence", financial_evidence)


@dataclass(frozen=True)
class SavedResearchMemoRun:
    """One selected identity and its original pins, with optional terminal output."""

    id: UUID
    inputs: MemoInput
    input_digest: str
    configuration: MemoConfiguration
    status: Literal["pending", "completed", "failed"]
    created_at: datetime
    completed_at: datetime | None
    output: ResearchMemoOutput | None
    cited_passages: tuple[contracts.CitedPassage, ...]
    failure: ResearchMemoFailure | None
    cited_financial_evidence: tuple[
        financial_analysis_sets.FinancialEvidenceReference, ...
    ] = ()


@dataclass(frozen=True)
class MemoClaim:
    """Application-issued ownership for one bounded writer invocation."""

    attempt_id: UUID
    token: UUID
    started_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class EligibleMemoWork:
    """Freshly claimed work; commit before invoking the writer."""

    run: SavedResearchMemoRun
    claim: MemoClaim


@dataclass(frozen=True)
class ActiveMemoClaim:
    """Another live invocation owns this run; no writer call is permitted."""

    run: SavedResearchMemoRun
    claim: MemoClaim


@dataclass(frozen=True)
class SavedMemoSuccess:
    """Reuse this immutable success without a new execution attempt."""

    run: SavedResearchMemoRun


@dataclass(frozen=True)
class MemoFailureOutcome:
    """A bounded memo failure, including when its durable write is unavailable.

    A waiting delivery also receives its observed attempt's recorded failure,
    independent of the selected run's current state.
    """

    run_id: UUID
    failure: ResearchMemoFailure
    recorded: bool


@dataclass(frozen=True)
class TerminalMemoJob:
    """The job is terminal and grants no permission to generate."""

    run: SavedResearchMemoRun


type MemoClaimResult = (
    EligibleMemoWork
    | ActiveMemoClaim
    | SavedMemoSuccess
    | MemoFailureOutcome
    | TerminalMemoJob
)


class MemoPersistenceUnavailableError(RuntimeError):
    """The memo store could not complete a transaction because storage is unavailable."""
