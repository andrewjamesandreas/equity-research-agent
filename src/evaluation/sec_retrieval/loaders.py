"""Load evaluation inputs and check references before database access."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evaluation.common import provenance
from evaluation.sec_retrieval import runs, scoring
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
    GoldenRetrievalSet,
    RetrievalScenario,
)
from app.services.research_jobs.sec_evidence.questions import (
    QUESTION_SET_DIRECTORY,
    QuestionSet,
    load_question_set,
)
from app.services.research_jobs.sec_evidence import retrieval_configuration
from app.config.strict_yaml_loader import load_yaml_mapping

EVALUATION_DIR = Path(__file__).resolve().parent
DEFAULT_DOCUMENT_SET_PATH = EVALUATION_DIR / "document_sets/aapl-2026-sec-v1.yaml"
DEFAULT_SCENARIO_PATH = EVALUATION_DIR / "scenarios/aapl-2026-baseline-v2.yaml"
DEFAULT_GOLDEN_SET_PATH = EVALUATION_DIR / "golden_sets/aapl-v3.yaml"
DEFAULT_QUESTION_SET_PATH = QUESTION_SET_DIRECTORY / "sec-core-v3.yaml"
DEFAULT_K_VALUES = (5,)
# Stored run labels predate the packet-policy enum; keep them unchanged.
_RETRIEVAL_MODES = {
    retrieval_configuration.SecEvidenceRetrievalPolicy.SEMANTIC: "semantic",
    retrieval_configuration.SecEvidenceRetrievalPolicy.HYBRID: "hybrid",
}


@dataclass(frozen=True, slots=True)
class EvaluationRequest:
    """Input paths and score cutoffs for one SEC retrieval evaluation.

    A configuration run takes its Question Set and K from the configuration,
    so it rejects ``scenario_path`` and ``question_set_path`` and accepts only
    the configuration's K. Otherwise an omitted scenario, Question Set or K
    uses this module's defaults.
    """

    document_set_path: Path = DEFAULT_DOCUMENT_SET_PATH
    golden_set_path: Path = DEFAULT_GOLDEN_SET_PATH
    scenario_path: Path | None = None
    question_set_path: Path | None = None
    k_values: tuple[int, ...] | None = None
    configuration_path: Path | None = None


class EvaluationInputReferenceError(ValueError):
    """A validated input refers to a different or missing pinned input."""


@dataclass(frozen=True, slots=True)
class EvaluationInputs:
    """Validated inputs of one configuration or scenario run."""

    documents: EvaluationDocumentSet
    scenario: RetrievalScenario
    golden: GoldenRetrievalSet
    question_set: QuestionSet
    k_values: tuple[int, ...]
    configuration: retrieval_configuration.SecRetrievalConfiguration | None = None

    @property
    def selection_k(self) -> int | None:
        if self.configuration is None:
            return None
        return self.configuration.execution_settings.evidence_selection.k

    def snapshot(self) -> dict[str, Any]:
        return runs.inputs_snapshot(
            documents=self.documents,
            scenario=self.scenario,
            golden=self.golden,
            question_set=self.question_set,
            k_values=self.k_values,
            configuration=self.configuration,
        )

    def policy_identities(self) -> dict[str, Any]:
        scenario = self.scenario
        packet_policy = retrieval_configuration.resolve_packet_policy(
            scenario.keyword_policy
        )
        identities = {
            "chunking": runs.to_json(scenario.chunking_policy),
            "embedding": runs.to_json(scenario.embedding_policy),
            "query": runs.to_json(scenario.query_policy),
            "retrieval": {
                **runs.to_json(scenario.retrieval_policy),
                "mode": _RETRIEVAL_MODES[packet_policy],
                "search_methods": [
                    str(method) for method in packet_policy.search_methods
                ],
            },
        }
        if scenario.keyword_policy is not None:
            identities["keyword"] = runs.to_json(scenario.keyword_policy)
        if self.configuration is not None:
            identities["evidence_selection"] = runs.to_json(
                self.configuration.execution_settings.evidence_selection
            )
        return identities

    def identity_digest(self) -> str:
        configuration = self.configuration
        identity = {
            "digests": [
                self.documents.content_digest,
                configuration.execution_digest
                if configuration is not None
                else self.scenario.content_digest,
                self.golden.content_digest,
                self.question_set.content_digest,
            ],
            "evaluator": runs.EVALUATOR_VERSION,
            "matching": [scoring.MATCHING_POLICY_ID, scoring.MATCHING_POLICY_VERSION],
            "k_values": self.k_values,
        }
        if configuration is not None:
            # A configuration run already lists execution_digest under "digests";
            # repeating it here is redundant, but saved runs are reused by an
            # identity that includes both, so removing either orphans them.
            identity["execution_digest"] = configuration.execution_digest
        return provenance.spaced_ascii_json_digest(identity)


def load_evaluation_inputs(request: EvaluationRequest) -> EvaluationInputs:
    """Load and cross-check the inputs a request names, before any database work.

    Raises:
        ValueError: If a configuration is combined with a scenario, Question
            Set or different K, K values are not unique positive integers, or
            an input file is invalid.
    """
    if request.configuration_path is None:
        inputs = _load_scenario_inputs(request)
    else:
        inputs = _load_configuration_inputs(request, request.configuration_path)
    scoring.validate_k_values(inputs.k_values)
    return inputs


def _load_scenario_inputs(request: EvaluationRequest) -> EvaluationInputs:
    question_set = load_question_set(
        request.question_set_path or DEFAULT_QUESTION_SET_PATH
    )
    documents, scenario, golden = load_draft_evaluation_inputs(
        request.document_set_path,
        request.scenario_path or DEFAULT_SCENARIO_PATH,
        request.golden_set_path,
        question_set=question_set,
    )
    return EvaluationInputs(
        documents,
        scenario,
        golden,
        question_set,
        DEFAULT_K_VALUES if request.k_values is None else request.k_values,
    )


def _load_configuration_inputs(
    request: EvaluationRequest, configuration_path: Path
) -> EvaluationInputs:
    if request.scenario_path is not None or request.question_set_path is not None:
        raise ValueError(
            "configuration cannot be combined with a scenario or Question Set"
        )
    configuration = retrieval_configuration.load_retrieval_configuration(
        configuration_path
    )
    settings = configuration.execution_settings
    k_values = (settings.evidence_selection.k,)
    if request.k_values is not None and request.k_values != k_values:
        raise ValueError("K conflicts with the configuration's evidence-selection K")
    documents, scenario, golden = load_configuration_evaluation_inputs(
        request.document_set_path, request.golden_set_path, configuration
    )
    return EvaluationInputs(
        documents, scenario, golden, settings.question_set, k_values, configuration
    )


def load_document_set(path: Path) -> EvaluationDocumentSet:
    """Load a pinned document manifest through strict YAML and model validation.

    Args:
        path: YAML document-set definition to read.

    Returns:
        Immutable document set with a verified or computed content digest.
    """
    return EvaluationDocumentSet.model_validate(load_yaml_mapping(path))


def load_scenario(path: Path) -> RetrievalScenario:
    """Load a versioned retrieval policy scenario from strict YAML.

    Args:
        path: YAML scenario definition to read.

    Returns:
        Immutable scenario with a verified or computed content digest.
    """
    return RetrievalScenario.model_validate(load_yaml_mapping(path))


def load_golden_set(path: Path) -> GoldenRetrievalSet:
    """Load draft evidence requirements and source-span labels from strict YAML.

    Args:
        path: YAML golden-set definition to read.

    Returns:
        Immutable golden set with a verified or computed content digest.
    """
    return GoldenRetrievalSet.model_validate(load_yaml_mapping(path))


def load_draft_evaluation_inputs(
    document_set_path: Path,
    scenario_path: Path,
    golden_set_path: Path,
    *,
    question_set: QuestionSet,
) -> tuple[EvaluationDocumentSet, RetrievalScenario, GoldenRetrievalSet]:
    """Load draft evaluation inputs and reject cross-file references before I/O work.

    This checks declared document-set and question-set identities, question IDs,
    and span document hashes, and applies production's executable-retrieval rule
    to the scenario's policies. Source text and offset verification require
    stored filings and take place in the later annotation-validation stage.

    Args:
        document_set_path: YAML manifest for existing SEC documents.
        scenario_path: YAML retrieval scenario to evaluate.
        golden_set_path: YAML evidence requirements and span labels.
        question_set: Pinned Question Set used for ID checks.

    Returns:
        Document set, scenario, and golden set in that order.

    Raises:
        EvaluationInputReferenceError: If cross-file identities disagree or a
            question or span refers to an unknown input.
        ValueError: If production retrieval cannot run the scenario's policies
            with the Question Set.
    """
    documents = load_document_set(document_set_path)
    scenario = load_scenario(scenario_path)
    golden = load_golden_set(golden_set_path)
    retrieval_configuration.require_executable_retrieval(
        chunking_policy=scenario.chunking_policy,
        embedding_policy=scenario.embedding_policy,
        query_policy=scenario.query_policy,
        retrieval_policy=scenario.retrieval_policy,
        keyword_policy=scenario.keyword_policy,
        question_set=question_set,
    )

    if scenario.document_set_id != documents.document_set_id:
        raise EvaluationInputReferenceError(
            "scenario document_set_id does not match document set"
        )
    _validate_evidence_references(documents, golden, question_set)
    return documents, scenario, golden


def load_configuration_evaluation_inputs(
    document_set_path: Path,
    golden_set_path: Path,
    configuration: retrieval_configuration.SecRetrievalConfiguration,
) -> tuple[EvaluationDocumentSet, RetrievalScenario, GoldenRetrievalSet]:
    """Validate evaluation-owned evidence inputs against a production configuration.

    The scenario is an adapter for existing preparation and retrieval, built
    from validated production policies. Configuration provenance is descriptive
    and does not require a source evaluation run to exist.

    Returns:
        Document set, scenario, and golden set in that order.
    """
    settings = configuration.execution_settings
    documents = load_document_set(document_set_path)
    golden = load_golden_set(golden_set_path)
    _validate_evidence_references(documents, golden, settings.question_set)
    scenario = RetrievalScenario(
        scenario_id=configuration.configuration_id,
        version=configuration.version,
        document_set_id=documents.document_set_id,
        chunking_policy=settings.chunking_policy,
        embedding_policy=settings.embedding_policy,
        query_policy=settings.query_policy,
        retrieval_policy=settings.retrieval_policy,
        keyword_policy=settings.keyword_policy,
    )
    return documents, scenario, golden


def _validate_evidence_references(
    documents: EvaluationDocumentSet,
    golden: GoldenRetrievalSet,
    questions: QuestionSet,
) -> None:
    if golden.document_set_id != documents.document_set_id:
        raise EvaluationInputReferenceError(
            "golden document_set_id does not match document set"
        )
    if (golden.question_set_id, golden.question_set_version) != (
        questions.set_id,
        questions.version,
    ):
        raise EvaluationInputReferenceError(
            "golden question set reference does not match pinned question set"
        )
    valid_questions = {question.question_id for question in questions.questions}
    unknown = {question.question_id for question in golden.questions} - valid_questions
    if unknown:
        raise EvaluationInputReferenceError(
            f"unknown golden question IDs: {', '.join(sorted(unknown))}"
        )
    valid_documents = {document.document_sha256 for document in documents.documents}
    unknown_documents = {
        span.document_sha256
        for question in golden.questions
        for requirement in question.evidence_requirements
        for span in requirement.acceptable_spans
    } - valid_documents
    if unknown_documents:
        raise EvaluationInputReferenceError(
            "golden spans reference documents outside the document set"
        )
