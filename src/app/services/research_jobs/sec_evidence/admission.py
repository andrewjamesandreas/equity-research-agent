"""Admit new SEC research input: trial limits and browser custom research.

Trial admission restricts new work to questions and filing counts over trusted
settings. Custom research builds a complete private snapshot from the browser's
question/count-only input and admits it through the same trial policy. Neither
runs during snapshot recovery or evaluation.
"""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config.settings import settings
from app.domain.contract_types import NonBlankText, canonical_content_digest
from app.services.research_jobs.sec_evidence.questions import (
    EvidenceQuestion,
    FixedQuery,
    QuestionSet,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    CHAMPION_CONFIGURATION_PATH,
    LatestFilingsPolicy,
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)

TRIAL_BASELINE_CONFIGURATION_PATH = CHAMPION_CONFIGURATION_PATH
MAX_TRIAL_CONFIGURATION_UPLOAD_BYTES = 4_194_304


class TrialWorkloadViolation(ValueError):
    """A trial submission contains unsupported content or execution settings."""


class StaleResearchBaseline(ValueError):
    """The form's resolved defaults differ from current application policies."""


@dataclass(frozen=True)
class TrialWorkloadLimits:
    """Operator limits at new admission, separate from immutable saved settings."""

    max_questions: int = 104
    max_filings_per_form: int = 3
    max_question_characters: int = 4000
    max_query_characters: int = 4000
    max_configuration_bytes: int = 1_048_576


def configured_trial_limits() -> TrialWorkloadLimits:
    return TrialWorkloadLimits(
        max_questions=settings.trial_max_questions,
        max_filings_per_form=settings.trial_max_filings_per_form,
        max_question_characters=settings.trial_max_question_characters,
        max_query_characters=settings.trial_max_query_characters,
        max_configuration_bytes=settings.trial_max_configuration_bytes,
    )


def check_trial_submission_shape(
    *, trial: bool, prompt: str | None, has_documents: bool
) -> None:
    """Reject a prompt or attachments from an account with trial limits."""
    if trial and (prompt is not None or has_documents):
        raise TrialWorkloadViolation(
            "Trial submissions support questions and filing counts only"
        )


def load_trial_baseline() -> SecRetrievalConfiguration:
    """Resolve the versioned application policy, independently of client input."""
    return load_retrieval_configuration(TRIAL_BASELINE_CONFIGURATION_PATH)


def broad_question(
    question_id: str, text: str, *, result_limit: int
) -> EvidenceQuestion:
    """Build one application-managed semantic query across selected filing types."""
    return EvidenceQuestion(
        question_id=question_id,
        category="Custom research",
        research_question=text,
        queries=(
            FixedQuery(
                question_id=question_id,
                query_id=f"{question_id}-trial-query",
                query=text,
                result_limit=result_limit,
            ),
        ),
    )


def admit_trial_configuration(
    configuration: SecRetrievalConfiguration,
    *,
    baseline: SecRetrievalConfiguration,
    limits: TrialWorkloadLimits,
) -> SecRetrievalConfiguration:
    """Validate full YAML against a trusted versioned baseline before registration.

    Unchanged default questions keep their complete curated queries and filters.
    Edited defaults may carry the original queries, which are discarded in
    favour of one broad query. Other query or technical overrides are rejected.
    """
    _check_workload_bounds(configuration, baseline, limits)
    admit = _QuestionAdmission(baseline.execution_settings.question_set)
    questions = tuple(
        admit(question, limits)
        for question in configuration.execution_settings.question_set.questions
    )
    return _with_admitted_questions(configuration, questions)


def _check_workload_bounds(
    configuration: SecRetrievalConfiguration,
    baseline: SecRetrievalConfiguration,
    limits: TrialWorkloadLimits,
) -> None:
    """Reject oversized payloads, technical overrides, and excess counts."""
    _check_serialised_configuration_size(configuration, limits)
    execution = configuration.execution_settings
    submitted_content = {"question_set", "latest_filings"}
    technical = execution.model_dump(mode="json", exclude=submitted_content)
    trusted_technical = baseline.execution_settings.model_dump(
        mode="json", exclude=submitted_content
    )
    if technical != trusted_technical:
        raise TrialWorkloadViolation(
            "Trial execution settings must match the trusted baseline"
        )
    scope = execution.latest_filings
    if scope is None:
        raise TrialWorkloadViolation("Trial submissions require bounded latest_filings")
    if any(count > limits.max_filings_per_form for count in scope.per_form.values()):
        raise TrialWorkloadViolation("Requested filing count exceeds the trial limit")
    if len(execution.question_set.questions) > limits.max_questions:
        raise TrialWorkloadViolation("Question count exceeds the trial limit")


def _check_serialised_configuration_size(
    configuration: SecRetrievalConfiguration, limits: TrialWorkloadLimits
) -> None:
    """Bound the parsed configuration by the size of its re-serialised JSON.

    Submission separately bounds the raw uploaded bytes before parsing.
    """
    if (
        len(configuration.model_dump_json().encode("utf-8"))
        > limits.max_configuration_bytes
    ):
        raise TrialWorkloadViolation("Configuration payload exceeds the trial limit")


class _QuestionAdmission:
    """Admit each submitted question against the curated default with its ID."""

    def __init__(self, trusted: QuestionSet) -> None:
        self._defaults = {
            question.question_id: question for question in trusted.questions
        }
        # New questions use the same application-managed search bound as defaults.
        self._result_limit = _broad_result_limit(trusted)

    def __call__(
        self, question: EvidenceQuestion, limits: TrialWorkloadLimits
    ) -> EvidenceQuestion:
        _check_text_bounds(question, limits)
        original = self._defaults.get(question.question_id)
        if (
            original is not None
            and question.research_question == original.research_question
        ):
            if question != original:
                raise TrialWorkloadViolation(
                    "Unchanged questions must retain their curated settings"
                )
            return original
        generated = broad_question(
            question.question_id,
            question.research_question,
            result_limit=self._result_limit,
        )
        if question != generated and not _carries_original_settings(question, original):
            raise TrialWorkloadViolation(
                "Edited or new questions require application-managed broad queries"
            )
        return generated


def _broad_result_limit(trusted: QuestionSet) -> int:
    """Return the largest curated per-query result limit, used for broad queries."""
    return max(
        query.result_limit
        for question in trusted.questions
        for query in question.queries
    )


def _trial_question_set(questions: tuple[EvidenceQuestion, ...]) -> QuestionSet:
    """Wrap admitted questions in the fixed trial Question Set identity."""
    return QuestionSet(set_id="trial-questions", version="v1", questions=questions)


def _carries_original_settings(
    question: EvidenceQuestion, original: EvidenceQuestion | None
) -> bool:
    """Whether an edited default differs from its original only in its text."""
    return (
        original is not None
        and question.model_copy(
            update={"research_question": original.research_question}
        )
        == original
    )


def _with_admitted_questions(
    configuration: SecRetrievalConfiguration,
    questions: tuple[EvidenceQuestion, ...],
) -> SecRetrievalConfiguration:
    """Rebuild the configuration around the admitted questions and their digest."""
    question_set = _trial_question_set(questions)
    payload = configuration.model_dump(mode="json", exclude={"execution_digest"})
    payload["execution_settings"]["question_set"] = question_set.model_dump(mode="json")
    # The identity describes actual admitted content, so changed questions/counts
    # never conflict with a previous submission's permanent registry identity.
    digest = canonical_content_digest(
        configuration.execution_settings.model_copy(
            update={"question_set": question_set}
        )
    )
    payload["configuration_id"] = f"trial-{digest}"
    payload["version"] = "v1"
    payload["provenance"] = {}
    return SecRetrievalConfiguration.model_validate(payload)


def _check_text_bounds(question: EvidenceQuestion, limits: TrialWorkloadLimits) -> None:
    if len(question.question_id) > 100:
        raise TrialWorkloadViolation(
            "Question identifiers must be at most 100 characters"
        )
    if len(question.research_question) > limits.max_question_characters:
        raise TrialWorkloadViolation("Question text exceeds the trial limit")
    if len(question.category) > 200 or (
        question.answer_guidance is not None
        and len(question.answer_guidance) > limits.max_question_characters
    ):
        raise TrialWorkloadViolation("Question metadata exceeds the trial limit")
    for query in question.queries:
        if len(query.query_id) > 200 or len(query.query) > limits.max_query_characters:
            raise TrialWorkloadViolation("Query text exceeds the trial limit")
        keywords = query.keyword_query
        if keywords is not None:
            entries = (keywords,) if isinstance(keywords, str) else keywords
            if sum(map(len, entries)) > limits.max_query_characters:
                raise TrialWorkloadViolation("Keyword text exceeds the trial limit")


class _InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResearchQuestionInput(_InputModel):
    """Optional curated identity and exact text; technical fields are server-owned."""

    default_question_id: NonBlankText | None = Field(default=None, max_length=100)
    text: NonBlankText


class FilingCounts(_InputModel):
    """All three form counts are positive strict integers, never search filters."""

    annual: Annotated[int, Field(alias="10-K", strict=True, ge=1)]
    quarterly: Annotated[int, Field(alias="10-Q", strict=True, ge=1)]
    current: Annotated[int, Field(alias="8-K", strict=True, ge=1)]


class CustomResearchInput(_InputModel):
    """Stable transport contract; live limits apply only after accepted replay lookup."""

    baseline_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    questions: tuple[ResearchQuestionInput, ...] = Field(min_length=1)
    filing_counts: FilingCounts

    @model_validator(mode="after")
    def unique_default_ids(self) -> "CustomResearchInput":
        ids = [
            q.default_question_id
            for q in self.questions
            if q.default_question_id is not None
        ]
        if len(ids) != len(set(ids)):
            raise ValueError("Default question identities must be unique")
        return self


class ResearchDefaults(_InputModel):
    """Authenticated editor defaults and active admission bounds."""

    contract_version: Literal["custom-research/v1"] = "custom-research/v1"
    baseline_version: str
    questions: tuple[ResearchQuestionInput, ...]
    filing_counts: FilingCounts
    limits: TrialWorkloadLimits


def research_defaults(
    baseline: SecRetrievalConfiguration, limits: TrialWorkloadLimits
) -> ResearchDefaults:
    """Expose editable content without exposing hidden execution settings."""
    scope = baseline.execution_settings.latest_filings
    if scope is None:
        raise ValueError("Custom research requires bounded application defaults")
    return ResearchDefaults(
        baseline_version=baseline.execution_digest,
        questions=tuple(
            ResearchQuestionInput(
                default_question_id=q.question_id, text=q.research_question
            )
            for q in baseline.execution_settings.question_set.questions
        ),
        filing_counts=FilingCounts.model_validate(dict(scope.per_form)),
        limits=limits,
    )


def build_custom_configuration(
    request: CustomResearchInput,
    *,
    baseline: SecRetrievalConfiguration,
    limits: TrialWorkloadLimits,
) -> SecRetrievalConfiguration:
    """Resolve once against the displayed baseline and reuse trusted trial admission.

    Curated identities retain complete queries only when their text is unchanged.
    Every other question receives direct semantic/keyword text and broad scope.
    """
    if request.baseline_version != baseline.execution_digest:
        raise StaleResearchBaseline(
            "Research defaults changed. Reload defaults and review your questions before submitting. No allowance was used."
        )
    if len(request.questions) > limits.max_questions:
        raise TrialWorkloadViolation("Question count exceeds the trial limit")
    originals = {
        q.question_id: q for q in baseline.execution_settings.question_set.questions
    }
    result_limit = _broad_result_limit(baseline.execution_settings.question_set)
    questions = []
    for index, item in enumerate(request.questions):
        original = originals.get(item.default_question_id)
        if item.default_question_id is not None and original is None:
            raise TrialWorkloadViolation(
                "Unknown default question identity; reload defaults"
            )
        if original is not None and item.text == original.research_question:
            questions.append(original)
        else:
            question_id = (
                original.question_id
                if original is not None
                else f"custom-{index}-{canonical_content_digest(item)[:24]}"
            )
            questions.append(
                broad_question(question_id, item.text, result_limit=result_limit)
            )
    question_set = _trial_question_set(tuple(questions))
    payload = baseline.model_dump(mode="json", exclude={"execution_digest"})
    payload["execution_settings"]["question_set"] = question_set.model_dump(mode="json")
    payload["execution_settings"]["latest_filings"] = LatestFilingsPolicy(
        per_form=request.filing_counts.model_dump(by_alias=True)
    ).model_dump(mode="json")
    resolved = SecRetrievalConfiguration.model_validate(payload)
    return admit_trial_configuration(resolved, baseline=baseline, limits=limits)
