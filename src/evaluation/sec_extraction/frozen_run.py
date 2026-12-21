"""Read a saved extraction run through one typed, verified view.

`checkpoint.create_run` writes a `RunSnapshot` with every run. Replay, rerun,
comparison and the saved-run check read it back only through
`open_frozen_run`, which verifies the run, case, attempt and review records
once and names what the requested purpose still lacks.
"""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from app.domain.contract_types import canonical_content_digest
from app.services.research_jobs.question_assessment import citations, visible_request
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionModelAttempt,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
)
from database.documents.assessment_evaluation_models import (
    AssessmentEvaluationAttempt,
    AssessmentEvaluationCase,
    AssessmentEvaluationReview,
    AssessmentEvaluationRun,
)
from evaluation.common import provenance
from evaluation.sec_extraction.configuration import AssessmentEvaluationEnvelope
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.review_contract import review_contract
from evaluation.sec_extraction.records import (
    CaseMeasurement,
    CaseReview,
    EvaluationBudget,
    ReviewExecution,
)
from evaluation.sec_extraction.fixtures import ReviewedCase, ReviewedFixtureSet
from evaluation.sec_extraction.recovery import committed_review_executions

METHOD_VERSION = "assessment-evaluation/v1"
# The evaluation command saves its configuration and prices files under these
# names. They are experiment settings, so comparison does not treat them as
# benchmark inputs.
EXPERIMENT_SETTING_SOURCES = frozenset({"configuration", "prices"})

Purpose = Literal["check", "compare", "prompt_compare", "replay", "rerun", "resume"]
"""What the caller will do with the run, which decides the prerequisites.

``check`` verifies the records only. ``resume`` names what review recovery
would need, for the saved-run check; resume itself reads the local report.
"""

_CALIBRATION_REFUSALS: dict[Purpose, str] = {
    "compare": "Review calibration runs do not measure assessment output",
    "prompt_compare": "Review calibration runs do not measure assessment output",
    "replay": "Calibration uses prewritten assessments with no responses to replay",
    "rerun": "Repeat a review calibration with --calibrate-review",
}
_NEEDS_CURRENT_METHOD = frozenset({"prompt_compare", "replay", "rerun", "resume"})
_NEEDS_SOURCES = frozenset({"replay", "rerun", "resume"})
_NEEDS_ANSWER_FORM = frozenset({"replay", "resume"})
_NEEDS_VERIFIED_REQUESTS = frozenset({"prompt_compare", "replay", "rerun"})
_PACKAGE_OPERATIONS: dict[Purpose, str] = {"replay": "Replay", "rerun": "Rerun"}


class SourceDocumentSnapshot(BaseModel):
    """A complete readable source file with a verified content checksum."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str | None = None
    text: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def verify_content(self) -> "SourceDocumentSnapshot":
        """Verify the checksum against the stored UTF-8 text."""
        if sha256(self.text.encode("utf-8")).hexdigest() != self.sha256:
            raise ValueError("Source document checksum differs from its text")
        return self


def _unobserved() -> dict[str, JsonValue]:
    return {
        "actual_provider_usage": None,
        "provider_model_revision": None,
        "unobserved_provider_work": None,
    }


def _is_absent(value: object) -> bool:
    return value is None


class RunSnapshot(BaseModel):
    """The frozen settings and inputs saved with a run before any model work.

    Its JSON dump is the run record's ``snapshot`` column. ``rerun`` and
    ``review_controls`` are left out of the dump when absent, as runs have
    always been saved.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    assessment_configuration: AssessmentConfiguration
    review_configuration: ModelConfiguration
    envelope: AssessmentEvaluationEnvelope | None
    benchmark: ReviewedFixtureSet
    prices: TokenPrices
    budget: EvaluationBudget
    source_documents: dict[str, SourceDocumentSnapshot]
    packages: dict[str, str]
    code_revision: str | None
    unknowns: dict[str, JsonValue] = Field(default_factory=_unobserved)
    rerun: dict[str, JsonValue] | None = Field(default=None, exclude_if=_is_absent)
    review_controls: dict[str, JsonValue] | None = Field(
        default=None, exclude_if=_is_absent
    )

    @property
    def is_review_calibration(self) -> bool:
        """Whether the run reviewed prewritten controls instead of assessing."""
        return self.review_controls is not None

    def benchmark_source_hashes(self) -> dict[str, str]:
        """Return the checksums of the saved sources that define the benchmark."""
        return {
            name: source.sha256
            for name, source in self.source_documents.items()
            if name not in EXPERIMENT_SETTING_SOURCES
        }


class FrozenRunError(ValueError):
    """A saved run is corrupt or lacks what the requested purpose needs.

    Attributes:
        corrupt: Saved records that contradict each other or their digests.
        missing: Prerequisites the purpose needs that the run does not have.
    """

    def __init__(
        self, *, corrupt: tuple[str, ...] = (), missing: tuple[str, ...] = ()
    ) -> None:
        self.corrupt = corrupt
        self.missing = missing
        super().__init__("; ".join((*corrupt, *missing)))


@dataclass(frozen=True)
class FrozenAttempt:
    """One saved provider attempt, unwrapped from its reservation if it has one.

    ``observation`` and ``attempt`` are None while provider work is unknown:
    the request was reserved but its response was never recorded.
    """

    record: AssessmentEvaluationAttempt
    observation: dict | None
    attempt: QuestionModelAttempt | None


@dataclass(frozen=True)
class FrozenReview:
    """One saved review, bound to its case's measured output."""

    record: AssessmentEvaluationReview
    execution: ReviewExecution


@dataclass(frozen=True)
class FrozenCase:
    """A saved case, verified against its benchmark fixture.

    ``prepared`` holds the span input recovered from the saved request, for
    purposes that verify requests; otherwise it is None.
    """

    record: AssessmentEvaluationCase
    fixture: ReviewedCase
    input: QuestionAssessmentInput
    request: dict | None
    prepared: PreparedCitationInput | None
    measurement: CaseMeasurement | None
    attempts: tuple[FrozenAttempt, ...]
    reviews: tuple[FrozenReview, ...]

    @property
    def case_id(self) -> str:
        """Return the benchmark case identity."""
        return self.record.case_id

    @property
    def review_request(self) -> dict | None:
        """Return the reviewer input saved before the case was reviewed."""
        return self.record.snapshot.get("review_request")

    @property
    def verdict(self) -> CaseReview | None:
        """Return the latest saved review verdict, if any review finished."""
        return next(
            (
                review.execution.verdict
                for review in reversed(self.reviews)
                if review.execution.verdict is not None
            ),
            None,
        )

    def phase_attempts(self, phase: str) -> tuple[FrozenAttempt, ...]:
        """Return this case's attempts for one phase, in saved order."""
        return tuple(item for item in self.attempts if item.record.phase == phase)


@dataclass(frozen=True)
class FrozenRun:
    """A saved run whose records were verified for one purpose."""

    saved: SavedAssessmentEvaluation
    snapshot: RunSnapshot
    cases: tuple[FrozenCase, ...]

    @property
    def record(self) -> AssessmentEvaluationRun:
        """Return the saved run row."""
        return self.saved.run


@dataclass
class _Problems:
    corrupt: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def open_frozen_run(saved: SavedAssessmentEvaluation, *, purpose: Purpose) -> FrozenRun:
    """Verify a saved run once and return its typed records.

    Args:
        saved: The committed rows of one run.
        purpose: What the caller will do, which decides the prerequisites.

    Returns:
        The run snapshot and each case's fixture, input, request, measurement,
        attempts and reviews.

    Raises:
        FrozenRunError: Saved records are corrupt, or the run lacks a
            prerequisite of the purpose. It lists every problem found.
    """
    problems = _Problems()
    snapshot = _read_snapshot(saved.run, problems)
    if snapshot is None:
        raise FrozenRunError(corrupt=tuple(problems.corrupt))
    _check_run_identity(saved, snapshot, problems)
    _check_run_prerequisites(saved, snapshot, purpose, problems)
    cases = _open_cases(saved, snapshot, purpose, problems)
    if problems.corrupt or problems.missing:
        raise FrozenRunError(
            corrupt=tuple(dict.fromkeys(problems.corrupt)),
            missing=tuple(dict.fromkeys(problems.missing)),
        )
    return FrozenRun(saved, snapshot, cases)


def _read_snapshot(
    run: AssessmentEvaluationRun, problems: _Problems
) -> RunSnapshot | None:
    try:
        return RunSnapshot.model_validate(run.snapshot)
    except ValidationError as error:
        for issue in error.errors():
            location = ".".join(str(part) for part in issue["loc"]) or "snapshot"
            problems.corrupt.append(f"Saved {location} is invalid: {issue['msg']}")
        return None


def _check_run_identity(
    saved: SavedAssessmentEvaluation, snapshot: RunSnapshot, problems: _Problems
) -> None:
    run = saved.run
    if snapshot.assessment_configuration.content_digest != run.configuration_digest:
        problems.corrupt.append("Saved configuration digest differs")
    benchmark = snapshot.benchmark
    if benchmark.digest != run.benchmark_digest:
        problems.corrupt.append("Saved benchmark digest differs")
    if benchmark.fixture_id != run.benchmark_id:
        problems.corrupt.append("Saved benchmark identity differs")
    if tuple(case.case_id for case in benchmark.cases) != tuple(
        row.case_id for row in saved.cases
    ):
        problems.corrupt.append("Saved cases differ from selected benchmark order")
    if tuple(row.case_order for row in saved.cases) != tuple(range(len(saved.cases))):
        problems.corrupt.append("Saved case order is incomplete")
    case_ids = {row.id for row in saved.cases}
    if any(
        row.case_record_id not in case_ids for row in (*saved.attempts, *saved.reviews)
    ):
        problems.corrupt.append("Attempt or review belongs to an unselected case")


def _check_run_prerequisites(
    saved: SavedAssessmentEvaluation,
    snapshot: RunSnapshot,
    purpose: Purpose,
    problems: _Problems,
) -> None:
    missing = problems.missing
    if snapshot.is_review_calibration and purpose in _CALIBRATION_REFUSALS:
        missing.append(_CALIBRATION_REFUSALS[purpose])
    if purpose in _NEEDS_CURRENT_METHOD and saved.run.method_version != METHOD_VERSION:
        missing.append(
            f"Saved evaluation method {saved.run.method_version} is unsupported"
        )
    if purpose in _PACKAGE_OPERATIONS:
        try:
            provenance.require_runtime_packages(
                snapshot.packages, operation=_PACKAGE_OPERATIONS[purpose]
            )
        except ValueError as error:
            missing.append(str(error))
    if purpose in _NEEDS_SOURCES and not snapshot.source_documents:
        missing.append("original source document snapshots")
    if purpose in _NEEDS_ANSWER_FORM:
        try:
            citations.answer_form(snapshot.assessment_configuration)
        except (ImportError, ValueError):
            missing.append("installed citation components and schema")
    if purpose == "rerun":
        _check_rerun_limits(snapshot, problems)
    if purpose == "resume":
        _check_resume_prerequisites(saved, snapshot, problems)


def _check_rerun_limits(snapshot: RunSnapshot, problems: _Problems) -> None:
    if not (
        snapshot.assessment_configuration.has_bounded_execution_limits
        and snapshot.review_configuration.has_bounded_execution_limits
    ):
        problems.missing.append("Rerun requires explicit saved invocation limits")


def _check_resume_prerequisites(
    saved: SavedAssessmentEvaluation, snapshot: RunSnapshot, problems: _Problems
) -> None:
    if not snapshot.assessment_configuration.has_bounded_execution_limits:
        problems.missing.append("explicit saved assessment execution limits")
    try:
        review_contract(snapshot.review_configuration).require_grader()
    except ValueError:
        problems.missing.append("a runnable v2 reviewer contract")
    try:
        committed_review_executions(saved, snapshot.review_configuration)
    except ValueError as error:
        problems.missing.append(str(error))


def _open_cases(
    saved: SavedAssessmentEvaluation,
    snapshot: RunSnapshot,
    purpose: Purpose,
    problems: _Problems,
) -> tuple[FrozenCase, ...]:
    fixtures = {case.case_id: case for case in snapshot.benchmark.cases}
    verify_requests = (
        purpose in _NEEDS_VERIFIED_REQUESTS and not snapshot.is_review_calibration
    )
    cases = []
    for record in saved.cases:
        fixture = fixtures.get(record.case_id)
        if fixture is None:
            continue
        cases.append(
            _open_case(
                saved,
                record,
                fixture,
                snapshot.assessment_configuration if verify_requests else None,
                problems,
            )
        )
    return tuple(cases)


def _open_case(
    saved: SavedAssessmentEvaluation,
    record: AssessmentEvaluationCase,
    fixture: ReviewedCase,
    request_configuration: AssessmentConfiguration | None,
    problems: _Problems,
) -> FrozenCase:
    question_input = fixture.question_input()
    request = _verified_request(record, fixture, question_input, problems)
    prepared = (
        _recovered_span_input(
            request, question_input, fixture, request_configuration, problems
        )
        if request_configuration is not None and question_input.evidence
        else None
    )
    return FrozenCase(
        record=record,
        fixture=fixture,
        input=question_input,
        request=request,
        prepared=prepared,
        measurement=_bound_measurement(record, fixture, problems),
        attempts=_case_attempts(saved, record, problems),
        reviews=_bound_reviews(saved, record, problems),
    )


def _verified_request(
    record: AssessmentEvaluationCase,
    fixture: ReviewedCase,
    question_input: QuestionAssessmentInput,
    problems: _Problems,
) -> dict | None:
    """Check the case's saved label, input and input digest; return its request."""
    case_id = record.case_id
    expected_input = question_input.model_dump(mode="json")
    request = record.snapshot.get("model_visible_request")
    if record.snapshot.get("label") != fixture.model_dump(mode="json"):
        problems.corrupt.append(f"Case {case_id} labels differ from benchmark")
    if record.snapshot.get("input") != expected_input:
        problems.corrupt.append(f"Case {case_id} evidence differs from benchmark")
    if not question_input.evidence and request is not None:
        problems.corrupt.append(f"Case {case_id} has a request but no evidence")
    if request is not None and not isinstance(request, dict):
        problems.corrupt.append(f"Case {case_id} request is malformed")
        return None
    if (
        canonical_content_digest(request if request is not None else expected_input)
        != record.input_digest
    ):
        problems.corrupt.append(f"Case {case_id} input digest differs")
    return request


def _bound_measurement(
    record: AssessmentEvaluationCase, fixture: ReviewedCase, problems: _Problems
) -> CaseMeasurement | None:
    """Return the saved measurement once it matches its case record."""
    case_id = record.case_id
    raw = record.snapshot.get("measurement")
    if raw is None:
        if record.status != "pending":
            problems.corrupt.append(f"Case {case_id} has no measurement")
        return None
    try:
        measurement = CaseMeasurement.model_validate(raw)
    except ValidationError:
        problems.corrupt.append(f"Case {case_id} measurement is invalid")
        return None
    if (
        measurement.output_digest != record.output_digest
        or measurement.case != fixture
        or measurement.input != fixture.question_input()
    ):
        problems.corrupt.append(f"Case {case_id} measurement differs from checkpoint")
    if record.status != ("failed" if measurement.failure else "completed"):
        problems.corrupt.append(f"Case {case_id} lifecycle differs from measurement")
    return measurement


def _recovered_span_input(
    request: dict | None,
    question_input: QuestionAssessmentInput,
    fixture: ReviewedCase,
    configuration: AssessmentConfiguration,
    problems: _Problems,
) -> PreparedCitationInput | None:
    """Return the request's span input once the request is what its pins send."""
    try:
        return visible_request.verify_saved_request(
            request,
            question_input,
            configuration,
            manifest_digest=fixture.prepared_manifest_digest,
        )
    except ValueError as error:
        problems.missing.append(f"Case {fixture.case_id}: {error}")
        return None


def _case_attempts(
    saved: SavedAssessmentEvaluation,
    record: AssessmentEvaluationCase,
    problems: _Problems,
) -> tuple[FrozenAttempt, ...]:
    """Unwrap each attempt from its reservation and check its identity."""
    rows = sorted(
        (row for row in saved.attempts if row.case_record_id == record.id),
        key=lambda row: (row.phase, row.attempt_order),
    )
    attempts = []
    for row in rows:
        # Reserved requests keep their response under "observation", which is
        # None until it is recorded; rows saved before reservations existed
        # are the response itself.
        observation = (
            row.snapshot["observation"]
            if "observation" in row.snapshot
            else row.snapshot
        )
        attempt = None
        if observation is not None:
            try:
                attempt = QuestionModelAttempt.model_validate(observation)
            except ValidationError:
                problems.corrupt.append(f"Case {record.case_id} attempt is invalid")
            else:
                if (
                    attempt.attempt_id != row.invocation_id
                    or attempt.outcome != row.outcome
                ):
                    problems.corrupt.append(
                        f"Case {record.case_id} attempt identity or outcome differs"
                    )
        attempts.append(FrozenAttempt(row, observation, attempt))
    return tuple(attempts)


def _bound_reviews(
    saved: SavedAssessmentEvaluation,
    record: AssessmentEvaluationCase,
    problems: _Problems,
) -> tuple[FrozenReview, ...]:
    """Return the case's reviews once each is bound to its measured output."""
    rows = sorted(
        (row for row in saved.reviews if row.case_record_id == record.id),
        key=lambda row: row.review_order,
    )
    reviews = []
    for row in rows:
        try:
            execution = ReviewExecution.model_validate(row.snapshot)
        except ValidationError:
            problems.corrupt.append(f"Case {record.case_id} review is invalid")
            continue
        if (
            row.output_digest != record.output_digest
            or execution.output_digest != record.output_digest
            or execution.case_id != record.case_id
            or row.status != ("failed" if execution.failure else "completed")
        ):
            problems.corrupt.append(
                f"Case {record.case_id} review is bound to another output"
            )
        reviews.append(FrozenReview(row, execution))
    return tuple(reviews)
