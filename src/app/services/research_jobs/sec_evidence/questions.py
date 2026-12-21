"""Versioned, repository-owned SEC evidence question and query contract.

Question Sets are loaded from strict YAML in the ``question_sets`` directory.

The content digest is SHA-256 over UTF-8 JSON of ``set_id``, ``version``, and
the ordered ``questions`` (including their ordered queries). Serialization uses
Pydantic's JSON-mode values, sorted object keys, compact separators, and
``ensure_ascii=False``. The ``content_digest`` field itself is excluded. Array
order is preserved; object-key order is irrelevant. No Unicode normalization or
whitespace rewriting is performed.
An absent or null ``keyword_query`` is omitted from serialization so existing
Question Set digests remain valid.
"""

from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.contract_types import NonBlankText, canonical_content_digest
from app.services.documents.regulatory_filings import policies
from app.config import strict_yaml_loader


QUESTION_SET_DIRECTORY = Path(__file__).with_name("question_sets")


class _ContractModel(BaseModel):
    """Reject unknown fields and keep validated contracts immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class QueryFilters(_ContractModel):
    """Narrow an already-authorized Selected Filing Set.

    Attributes:
        accession_number: Optional canonical SEC accession number.
        form_type: Optional SEC form type.
        filing_section: Optional normalized section.
    """

    accession_number: str | None = Field(
        default=None, pattern=r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$"
    )
    form_type: NonBlankText | None = None
    filing_section: policies.FilingSection | None = None


class FixedQuery(_ContractModel):
    """Identify a repository-owned query within its research question.

    Attributes:
        query: Nonblank retrieval text.
        result_limit: Maximum results, from 1 through 20.
        filters: Optional narrowing inside the caller's filing set.
        question_id: ID of the containing question.
        query_id: ID unique across the Question Set.
        keyword_query: Optional wording or nonempty alternatives. Each entry
            requires all its terms; alternatives match with OR. Defaults to query.
    """

    query: NonBlankText
    result_limit: int = Field(ge=1, le=20, strict=True)
    filters: QueryFilters = Field(default_factory=QueryFilters)
    question_id: NonBlankText
    query_id: NonBlankText
    keyword_query: (
        NonBlankText | Annotated[tuple[NonBlankText, ...], Field(min_length=1)] | None
    ) = Field(default=None, exclude_if=lambda value: value is None)


class EvidenceQuestion(_ContractModel):
    """Describe what to research and how to retrieve supporting evidence.

    Attributes:
        question_id: Stable ID unique across the Question Set.
        category: Research category.
        research_question: Question to answer from the evidence.
        answer_guidance: Optional guidance for a later synthesis step.
        queries: Nonempty, ordered fixed retrieval queries.
    """

    question_id: NonBlankText
    category: NonBlankText
    research_question: NonBlankText
    answer_guidance: NonBlankText | None = None
    queries: tuple[FixedQuery, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_query_ownership(self) -> "EvidenceQuestion":
        """Require every fixed query to identify its containing question."""

        if any(query.question_id != self.question_id for query in self.queries):
            raise ValueError("fixed query question_id must match its question")
        return self


class QuestionSet(_ContractModel):
    """Hold ordered questions and verify their canonical content digest.

    Attributes:
        set_id: Stable repository-owned Question Set ID.
        version: Explicit configuration version.
        questions: Nonempty questions in execution order.
        content_digest: SHA-256 digest computed on creation and checked on load.
    """

    set_id: NonBlankText
    version: NonBlankText
    questions: tuple[EvidenceQuestion, ...] = Field(min_length=1)
    content_digest: str = ""

    @model_validator(mode="after")
    def validate_set_and_digest(self) -> "QuestionSet":
        """Check ID uniqueness and compute or verify the content digest.

        Returns:
            The validated Question Set with its computed digest.

        Raises:
            ValueError: IDs are duplicated or a supplied digest is stale.
        """

        question_ids = [question.question_id for question in self.questions]
        if len(question_ids) != len(set(question_ids)):
            raise ValueError("question IDs must be unique within a Question Set")

        query_ids = [
            query.query_id for question in self.questions for query in question.queries
        ]
        if len(query_ids) != len(set(query_ids)):
            raise ValueError("fixed query IDs must be unique within a Question Set")

        digest = canonical_content_digest(self)
        if self.content_digest and self.content_digest != digest:
            raise ValueError("content_digest does not match Question Set content")
        object.__setattr__(self, "content_digest", digest)
        return self


def load_question_set(path: Path) -> QuestionSet:
    """Load and validate one repository-owned Question Set YAML file.

    Args:
        path: Path to a single YAML document containing a Question Set mapping.

    Returns:
        The immutable, digest-checked Question Set.

    Raises:
        OSError: The file cannot be read.
        yaml.YAMLError: YAML is malformed, ambiguous, or contains aliases.
        pydantic.ValidationError: The document violates the Question Set contract.
        ValueError: The YAML document is not a mapping.
    """
    return QuestionSet.model_validate(strict_yaml_loader.load_yaml_mapping(path))
