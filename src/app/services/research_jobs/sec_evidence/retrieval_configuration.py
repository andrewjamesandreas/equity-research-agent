"""Load and snapshot SEC retrieval policies and settings without evaluation I/O."""

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)
from tiktoken import list_encoding_names

from app.domain import sec_filings
from app.domain.contract_types import NonBlankText, canonical_content_digest
from app.services.documents.regulatory_filings import policies
from app.services.research_jobs.sec_evidence.questions import (
    QuestionSet,
    load_question_set,
)
from app.config import strict_yaml_loader


CHAMPION_CONFIGURATION_PATH = (
    Path(__file__).with_name("configurations") / "champion-v6.yaml"
)
RRF_POLICY_ID = "rrf"
RRF_POLICY_VERSION = "v1"


class SearchMethod(StrEnum):
    """Search method that produced a fixed query's ranked citations."""

    SEMANTIC = "semantic"
    KEYWORD = "keyword"


class SecEvidenceRetrievalPolicy(StrEnum):
    """Version-one packet policies; hybrid pins English PostgreSQL full-text search."""

    SEMANTIC = RRF_POLICY_ID
    HYBRID = "rrf_hybrid"

    @property
    def search_methods(self) -> tuple[SearchMethod, ...]:
        """Return required methods in fixed-query publication order."""
        if self is SecEvidenceRetrievalPolicy.HYBRID:
            return (SearchMethod.SEMANTIC, SearchMethod.KEYWORD)
        return (SearchMethod.SEMANTIC,)


def validate_embedding_revision(value: str) -> str:
    """Require a commit-shaped revision so a scenario cannot use a moving tag.

    Args:
        value: Embedding model revision to validate.

    Returns:
        The unchanged revision.

    Raises:
        ValueError: If the revision is not a lowercase 40- or 64-digit hex ID.
    """
    if len(value) not in (40, 64) or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(
            "model_revision must be an immutable 40- or 64-character lowercase hex commit"
        )
    return value


class Policy(BaseModel):
    """Immutable policy identity with an explicit implementation version."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    policy_id: NonBlankText
    version: NonBlankText


class RetrievalPolicy(Policy):
    """Identify fusion semantics and their positive RRF smoothing constant."""

    rrf_k: int = Field(strict=True, gt=0)


class KeywordSearchPolicy(Policy):
    """Pinned PostgreSQL search semantics supported by the chunk GIN index."""

    policy_id: Literal["postgres_fts"] = "postgres_fts"
    version: Literal["v1", "v2"] = "v1"
    enabled: bool = Field(default=True, strict=True)
    text_search_config: Literal["english"] = "english"


def resolve_packet_policy(
    keyword_policy: KeywordSearchPolicy | None,
) -> SecEvidenceRetrievalPolicy:
    """Return hybrid when keyword search is pinned and enabled, else semantic."""
    if keyword_policy is not None and keyword_policy.enabled:
        return SecEvidenceRetrievalPolicy.HYBRID
    return SecEvidenceRetrievalPolicy.SEMANTIC


def require_executable_retrieval(
    *,
    chunking_policy: policies.ChunkingPolicy,
    embedding_policy: policies.EmbeddingPolicy,
    query_policy: Policy,
    retrieval_policy: RetrievalPolicy,
    keyword_policy: KeywordSearchPolicy | None,
    question_set: QuestionSet,
) -> None:
    """Reject policy identities and combinations the fixed-query executor cannot run.

    ResearchJob configurations and the retrieval evaluation's scenarios both
    apply this rule before any retrieval work.

    Args:
        chunking_policy: Chunking policy whose reserved identity and tokenizer
            must be supported.
        embedding_policy: Embedding policy that must use a pinned
            sentence-transformers revision.
        query_policy: Query policy; only fixed/v1 is supported.
        retrieval_policy: Fusion policy; only rrf/v1 is supported.
        keyword_policy: Optional keyword policy; enabled postgres_fts/v1 accepts
            only single keyword wordings.
        question_set: Question Set whose fixed queries the policies will run.

    Raises:
        ValueError: If any policy or policy combination is unsupported.
    """
    policies.validate_historical_policy_definitions(chunking_policy, embedding_policy)
    if (query_policy.policy_id, query_policy.version) != ("fixed", "v1"):
        raise ValueError("Unsupported query policy; expected fixed/v1")
    if (retrieval_policy.policy_id, retrieval_policy.version) != (
        RRF_POLICY_ID,
        RRF_POLICY_VERSION,
    ):
        raise ValueError("Unsupported retrieval policy; expected rrf/v1")
    if embedding_policy.policy_id != "sentence_transformers":
        raise ValueError("Unsupported embedding policy; expected sentence_transformers")
    validate_embedding_revision(embedding_policy.model_revision)
    if chunking_policy.tokenizer not in list_encoding_names():
        raise ValueError("Unsupported chunking tokenizer")
    if (
        keyword_policy is not None
        and keyword_policy.enabled
        and keyword_policy.version == "v1"
        and any(
            isinstance(query.keyword_query, tuple)
            for question in question_set.questions
            for query in question.queries
        )
    ):
        raise ValueError("Keyword alternatives require postgres_fts/v2")


class _ConfigurationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceSelection(_ConfigurationModel):
    """Maximum fused chunks retained per question, independently of search limits."""

    k: int = Field(strict=True, gt=0)


class LatestFilingsPolicy(_ConfigurationModel):
    """ResearchJob-only retrieval counts that also cap the Selected Filing Set.

    Preparation selects at most max(2, count) of the latest filings per form and
    completes every selected document; retrieval then searches up to `count`.
    """

    per_form: Mapping[
        sec_filings.SecFormType, Annotated[int, Field(strict=True, gt=0)]
    ] = Field(min_length=1)

    @model_serializer(mode="plain")
    def serialize_policy(self) -> dict[str, dict[str, int]]:
        """Serialize frozen counts as an ordinary JSON-compatible mapping."""
        return {"per_form": {form: count for form, count in self.per_form.items()}}

    @model_validator(mode="after")
    def freeze_counts(self) -> Self:
        """Freeze validated counts so a registered execution policy cannot mutate.

        Returns:
            This policy with a read-only per-form mapping.
        """
        # A frozen Pydantic model alone does not freeze nested dictionaries.
        object.__setattr__(self, "per_form", MappingProxyType(dict(self.per_form)))
        return self


class RetrievalExecutionSettings(_ConfigurationModel):
    """Complete resolved policies and Question Set content used for execution."""

    chunking_policy: policies.ChunkingPolicy
    embedding_policy: policies.EmbeddingPolicy
    question_set: QuestionSet
    query_policy: Policy
    retrieval_policy: RetrievalPolicy
    keyword_policy: KeywordSearchPolicy | None
    evidence_selection: EvidenceSelection
    latest_filings: LatestFilingsPolicy | None = None

    @model_serializer(mode="wrap")
    def serialize_settings(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        """Omit the absent policy to preserve historical snapshots and digests."""
        payload = handler(self)
        if self.latest_filings is None:
            payload.pop("latest_filings", None)
        return payload

    @property
    def packet_policy(self) -> SecEvidenceRetrievalPolicy:
        """Resolve required search methods from the pinned keyword settings."""
        return resolve_packet_policy(self.keyword_policy)

    @field_validator("chunking_policy", "embedding_policy", mode="before")
    @classmethod
    def validate_policy_scalar_types(cls, value: object) -> object:
        """Keep YAML limits and flags strict without changing legacy contracts."""
        if isinstance(value, dict):
            for name in (
                "max_tokens",
                "overlap_tokens",
                "embedding_dimension",
                "batch_size",
            ):
                if (
                    name in value
                    and value[name] is not None
                    and type(value[name]) is not int
                ):
                    raise ValueError(f"{name} must be an integer")
            if "normalization" in value and type(value["normalization"]) is not bool:
                raise ValueError("normalization must be a boolean")
        return value

    @model_validator(mode="after")
    def validate_executable_policies(self) -> Self:
        """Reject policy identities and combinations the executor cannot run."""
        require_executable_retrieval(
            chunking_policy=self.chunking_policy,
            embedding_policy=self.embedding_policy,
            query_policy=self.query_policy,
            retrieval_policy=self.retrieval_policy,
            keyword_policy=self.keyword_policy,
            question_set=self.question_set,
        )
        return self


class ConfigurationProvenance(_ConfigurationModel):
    """Descriptive origin metadata; never looked up or used in execution identity."""

    source_eval_run_id: UUID | None = None


class SecRetrievalConfiguration(_ConfigurationModel):
    """Immutable configuration snapshot with a digest of execution settings only."""

    configuration_id: NonBlankText
    version: NonBlankText
    execution_settings: RetrievalExecutionSettings
    provenance: ConfigurationProvenance = Field(default_factory=ConfigurationProvenance)
    execution_digest: str = ""

    @model_validator(mode="after")
    def validate_execution_digest(self) -> Self:
        """Compute execution identity and reject a stale supplied digest."""
        digest = canonical_content_digest(self.execution_settings)
        if self.execution_digest and self.execution_digest != digest:
            raise ValueError(
                "execution_digest does not match resolved execution settings"
            )
        object.__setattr__(self, "execution_digest", digest)
        return self


class _QuestionSetReference(_ConfigurationModel):
    path: NonBlankText


def load_retrieval_configuration(
    path: Path = CHAMPION_CONFIGURATION_PATH,
) -> SecRetrievalConfiguration:
    """Load champion or private YAML and resolve its exact Question Set content.

    Question Sets may be inline snapshots or ``{path: ...}`` references. Relative
    references resolve beside the configuration file, independently of cwd.
    Returned snapshots contain no file references and can be recovered using
    ``SecRetrievalConfiguration.model_validate`` without reading files again.

    Args:
        path: Configuration YAML path; defaults to the application champion.

    Returns:
        The validated, immutable snapshot and its execution digest.

    Raises:
        OSError: A configuration or referenced Question Set cannot be read.
        yaml.YAMLError: A YAML file is malformed or ambiguous.
        pydantic.ValidationError: Content or the supplied digest is invalid.
        ValueError: A YAML root is not a mapping.
    """
    payload = strict_yaml_loader.load_yaml_mapping(path)
    return _resolve_configuration(payload, base_directory=path.parent)


def load_retrieval_configuration_text(content: str) -> SecRetrievalConfiguration:
    """Resolve uploaded YAML with an inline Question Set and no filesystem access."""
    return _resolve_configuration(
        strict_yaml_loader.load_yaml_mapping_text(content), base_directory=None
    )


def _resolve_configuration(
    payload: dict[str, object], *, base_directory: Path | None
) -> SecRetrievalConfiguration:
    settings = payload.get("execution_settings")
    if isinstance(settings, dict):
        question_set = settings.get("question_set")
        if isinstance(question_set, dict) and "path" in question_set:
            reference = _QuestionSetReference.model_validate(question_set)
            if base_directory is None:
                raise ValueError(
                    "Uploaded configuration must include an inline Question Set"
                )
            resolved = load_question_set(base_directory / reference.path)
            settings["question_set"] = resolved.model_dump(mode="json")
    return SecRetrievalConfiguration.model_validate(payload)
