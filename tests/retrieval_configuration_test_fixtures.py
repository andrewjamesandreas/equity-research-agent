"""Small private snapshots for configuration-policy and submission contracts."""

from app.services.research_jobs.sec_evidence.questions import (
    QUESTION_SET_DIRECTORY,
    QuestionSet,
    load_question_set,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)

SEC_CORE_V1_PATH = QUESTION_SET_DIRECTORY / "sec-core-v1.yaml"


def load_sec_core_v1_questions() -> QuestionSet:
    """Load the repository's sec-core v1 Question Set for input-contract tests."""
    return load_question_set(SEC_CORE_V1_PATH)


def build_small_retrieval_configuration(
    champion: SecRetrievalConfiguration,
) -> SecRetrievalConfiguration:
    """Keep real policies and ordered queries without the full champion catalog."""
    payload = champion.model_dump(mode="json", exclude={"execution_digest"})
    payload["configuration_id"] = "fixture-private-retrieval"
    questions = payload["execution_settings"]["question_set"]
    questions.update(set_id="fixture-private-questions", version="v1")
    questions["questions"] = questions["questions"][:2]
    questions.pop("content_digest")
    return SecRetrievalConfiguration.model_validate(payload)
