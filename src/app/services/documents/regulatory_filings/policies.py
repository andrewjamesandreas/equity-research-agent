"""Data models and policy contracts for chunking & embedding of regulatory filings."""

import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from functools import cache
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.config.strict_yaml_loader import load_yaml_mapping


class FilingSection(StrEnum):
    # Company / operating information
    BUSINESS = "business"
    PROPERTIES = "properties"

    # Risks
    RISK_FACTORS = "risk_factors"
    CYBERSECURITY = "cybersecurity"
    MINE_SAFETY = "mine_safety"

    # Financial information
    FINANCIAL_STATEMENTS = "financial_statements"
    MD_AND_A = "management_discussion_and_analysis"
    MARKET_RISK = "market_risk"
    RESULTS_OF_OPERATIONS = "results_of_operations"
    FINANCIAL_STATEMENTS_AND_EXHIBITS = "financial_statements_and_exhibits"

    # Capital structure / securities
    EQUITY_AND_STOCKHOLDER_MATTERS = "equity_and_stockholder_matters"
    SECURITIES_SALES = "securities_sales"
    SECURITY_HOLDER_RIGHTS = "security_holder_rights"
    LISTING_AND_TRADING = "listing_and_trading"

    # Debt / financing
    FINANCIAL_OBLIGATIONS = "financial_obligations"
    DEFAULTS = "defaults"

    # Transactions / corporate actions
    MATERIAL_AGREEMENTS = "material_agreements"
    ACQUISITIONS_AND_DISPOSITIONS = "acquisitions_and_dispositions"
    EXIT_AND_DISPOSAL_ACTIVITIES = "exit_and_disposal_activities"
    MATERIAL_IMPAIRMENTS = "material_impairments"
    BANKRUPTCY = "bankruptcy"

    # Governance / management
    CORPORATE_GOVERNANCE = "corporate_governance"
    MANAGEMENT_CHANGES = "management_changes"
    EXECUTIVE_COMPENSATION = "executive_compensation"
    OWNERSHIP = "ownership"
    RELATED_PARTY_TRANSACTIONS = "related_party_transactions"
    SHAREHOLDER_VOTING = "shareholder_voting"

    # Accounting / audit / controls
    ACCOUNTING_AND_AUDIT = "accounting_and_audit"
    CONTROLS_AND_PROCEDURES = "controls_and_procedures"
    ACCOUNTING_RESTATEMENTS = "accounting_restatements"
    AUDITOR_CHANGES = "auditor_changes"

    # Legal / regulatory
    LEGAL_PROCEEDINGS = "legal_proceedings"
    REGULATION_FD = "regulation_fd"
    CODE_OF_ETHICS = "code_of_ethics"

    # Other SEC disclosure
    OTHER_INFORMATION = "other_information"
    OTHER_EVENTS = "other_events"
    EXHIBITS = "exhibits"

    # Structural
    COVER_PAGE = "cover_page"
    TABLE_OF_CONTENTS = "table_of_contents"
    SIGNATURES = "signatures"

    UNKNOWN = "unknown"


NORMALIZED_FILING_SECTIONS: dict[tuple[str, ...], FilingSection] = {
    # -------------------------------------------------------------------------
    # Form 10-K
    # tuple shape: ("10-K", item)
    # -------------------------------------------------------------------------
    ("10-K", "1"): FilingSection.BUSINESS,
    ("10-K", "1A"): FilingSection.RISK_FACTORS,
    ("10-K", "1C"): FilingSection.CYBERSECURITY,
    ("10-K", "2"): FilingSection.PROPERTIES,
    ("10-K", "3"): FilingSection.LEGAL_PROCEEDINGS,
    ("10-K", "4"): FilingSection.MINE_SAFETY,
    ("10-K", "5"): FilingSection.EQUITY_AND_STOCKHOLDER_MATTERS,
    ("10-K", "7"): FilingSection.MD_AND_A,
    ("10-K", "7A"): FilingSection.MARKET_RISK,
    ("10-K", "8"): FilingSection.FINANCIAL_STATEMENTS,
    ("10-K", "9"): FilingSection.ACCOUNTING_AND_AUDIT,
    ("10-K", "9A"): FilingSection.CONTROLS_AND_PROCEDURES,
    ("10-K", "9B"): FilingSection.OTHER_INFORMATION,
    ("10-K", "10"): FilingSection.CORPORATE_GOVERNANCE,
    ("10-K", "11"): FilingSection.EXECUTIVE_COMPENSATION,
    ("10-K", "12"): FilingSection.OWNERSHIP,
    ("10-K", "13"): FilingSection.RELATED_PARTY_TRANSACTIONS,
    ("10-K", "14"): FilingSection.ACCOUNTING_AND_AUDIT,
    ("10-K", "15"): FilingSection.EXHIBITS,
    # -------------------------------------------------------------------------
    # Form 10-Q
    # tuple shape: ("10-Q", part, item)
    # -------------------------------------------------------------------------
    # Part I — Financial Information
    ("10-Q", "I", "1"): FilingSection.FINANCIAL_STATEMENTS,
    ("10-Q", "I", "2"): FilingSection.MD_AND_A,
    ("10-Q", "I", "3"): FilingSection.MARKET_RISK,
    ("10-Q", "I", "4"): FilingSection.CONTROLS_AND_PROCEDURES,
    # Part II — Other Information
    ("10-Q", "II", "1"): FilingSection.LEGAL_PROCEEDINGS,
    ("10-Q", "II", "1A"): FilingSection.RISK_FACTORS,
    ("10-Q", "II", "2"): FilingSection.SECURITIES_SALES,
    ("10-Q", "II", "3"): FilingSection.DEFAULTS,
    ("10-Q", "II", "4"): FilingSection.MINE_SAFETY,
    ("10-Q", "II", "5"): FilingSection.OTHER_INFORMATION,
    ("10-Q", "II", "6"): FilingSection.EXHIBITS,
    # -------------------------------------------------------------------------
    # Form 8-K
    # tuple shape: ("8-K", item)
    # -------------------------------------------------------------------------
    # Section 1 — Registrant's Business and Operations
    ("8-K", "1.01"): FilingSection.MATERIAL_AGREEMENTS,
    ("8-K", "1.02"): FilingSection.MATERIAL_AGREEMENTS,
    ("8-K", "1.03"): FilingSection.BANKRUPTCY,
    ("8-K", "1.04"): FilingSection.MINE_SAFETY,
    ("8-K", "1.05"): FilingSection.CYBERSECURITY,
    # Section 2 — Financial Information
    ("8-K", "2.01"): FilingSection.ACQUISITIONS_AND_DISPOSITIONS,
    ("8-K", "2.02"): FilingSection.RESULTS_OF_OPERATIONS,
    ("8-K", "2.03"): FilingSection.FINANCIAL_OBLIGATIONS,
    ("8-K", "2.04"): FilingSection.FINANCIAL_OBLIGATIONS,
    ("8-K", "2.05"): FilingSection.EXIT_AND_DISPOSAL_ACTIVITIES,
    ("8-K", "2.06"): FilingSection.MATERIAL_IMPAIRMENTS,
    # Section 3 — Securities and Trading Markets
    ("8-K", "3.01"): FilingSection.LISTING_AND_TRADING,
    ("8-K", "3.02"): FilingSection.SECURITIES_SALES,
    ("8-K", "3.03"): FilingSection.SECURITY_HOLDER_RIGHTS,
    # Section 4 — Matters Related to Accountants and Financial Statements
    ("8-K", "4.01"): FilingSection.AUDITOR_CHANGES,
    ("8-K", "4.02"): FilingSection.ACCOUNTING_RESTATEMENTS,
    # Section 5 — Corporate Governance and Management
    ("8-K", "5.01"): FilingSection.CORPORATE_GOVERNANCE,
    ("8-K", "5.02"): FilingSection.MANAGEMENT_CHANGES,
    ("8-K", "5.03"): FilingSection.CORPORATE_GOVERNANCE,
    ("8-K", "5.04"): FilingSection.CORPORATE_GOVERNANCE,
    ("8-K", "5.05"): FilingSection.CODE_OF_ETHICS,
    ("8-K", "5.06"): FilingSection.CORPORATE_GOVERNANCE,
    ("8-K", "5.07"): FilingSection.SHAREHOLDER_VOTING,
    ("8-K", "5.08"): FilingSection.CORPORATE_GOVERNANCE,
    # Section 6 — Asset-Backed Securities
    # These don't fit especially cleanly into the current semantic taxonomy.
    ("8-K", "6.01"): FilingSection.OTHER_INFORMATION,
    ("8-K", "6.02"): FilingSection.OTHER_INFORMATION,
    ("8-K", "6.03"): FilingSection.OTHER_INFORMATION,
    ("8-K", "6.04"): FilingSection.OTHER_INFORMATION,
    ("8-K", "6.05"): FilingSection.OTHER_INFORMATION,
    # Section 7 — Regulation FD
    ("8-K", "7.01"): FilingSection.REGULATION_FD,
    # Section 8 — Other Events
    ("8-K", "8.01"): FilingSection.OTHER_EVENTS,
    # Section 9 — Financial Statements and Exhibits
    ("8-K", "9.01"): FilingSection.FINANCIAL_STATEMENTS_AND_EXHIBITS,
}

# -------------------------------------------------------------------------
# Chunking
# -------------------------------------------------------------------------


class ChunkingStrategy(StrEnum):
    """The strategy used to select safe document chunk boundaries."""

    DOCUMENT = "document"


class ChunkingPolicy(BaseModel):
    """Immutable document-boundary and tokenizer contract for filing chunks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str
    version: str
    strategy: ChunkingStrategy
    tokenizer: str = "cl100k_base"
    max_tokens: int
    overlap_tokens: int

    @model_validator(mode="after")
    def validate_token_limits(self) -> "ChunkingPolicy":
        """Reject token limits that cannot produce deterministic progress."""

        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be greater than zero")
        if not 0 <= self.overlap_tokens < self.max_tokens:
            raise ValueError(
                "overlap_tokens must be non-negative and less than max_tokens"
            )
        return self


# -------------------------------------------------------------------------
# SEC parser releases
# -------------------------------------------------------------------------


SEC_DOCUMENT_POLICY_ID = "sec_document"


class RetiredSecParserError(ValueError):
    """A policy or job requires an SEC parser release this worker no longer runs."""


@dataclass(frozen=True)
class SecParserRelease:
    """One numbered `sec_document` policy and the parser rules it requires.

    Attributes:
        policy: The reserved chunking policy; its version names the release.
        parser_id: The `parser_version` of the implementing parser class.
        requires_nonempty: Chunking fails, instead of publishing, when a filing
            of any form yields no chunks.
        fenced: Jobs queue on the release's own worker stream, and Postgres
            checks the publishing parser. A fenced release needs a
            publication-guard migration.
    """

    policy: ChunkingPolicy
    parser_id: str
    requires_nonempty: bool
    fenced: bool

    @property
    def version(self) -> str:
        """Return the numbered policy version, such as `v27`."""
        return self.policy.version


# The releases this worker runs, in version order. The policy catalogue,
# worker streams, chunk publication rules and the parser evaluation derive
# their tables from it. Earlier releases are retired: their jobs fail.
SEC_PARSER_RELEASES = (
    SecParserRelease(
        policy=ChunkingPolicy(
            policy_id=SEC_DOCUMENT_POLICY_ID,
            version="v27",
            strategy=ChunkingStrategy.DOCUMENT,
            tokenizer="cl100k_base",
            max_tokens=400,
            overlap_tokens=25,
        ),
        parser_id="current-report-layout/v27",
        requires_nonempty=True,
        fenced=True,
    ),
)
CURRENT_SEC_PARSER_RELEASE = SEC_PARSER_RELEASES[-1]


def sec_parser_release(version: str) -> SecParserRelease:
    """Return the supported release for a `sec_document` policy version.

    Raises:
        RetiredSecParserError: No supported release has this version.
    """
    for release in SEC_PARSER_RELEASES:
        if release.version == version:
            return release
    raise RetiredSecParserError(
        f"Worker does not support SEC parser policy {SEC_DOCUMENT_POLICY_ID}/{version}"
    )


def expected_filing_parser_version(policy_id: str, version: str) -> str:
    """Return the parser a chunking policy requires.

    Custom policies, and `sec_document` versions that are not numbered, use the
    current parser.

    Raises:
        RetiredSecParserError: A numbered `sec_document` version is retired.
    """
    if policy_id != SEC_DOCUMENT_POLICY_ID or not re.fullmatch(r"v[0-9]+", version):
        return CURRENT_SEC_PARSER_RELEASE.parser_id
    return sec_parser_release(version).parser_id


def worker_parser_version(required: str) -> str:
    """Return the parser this worker runs for a job's required parser.

    Raises:
        RetiredSecParserError: The job requires a retired parser release.
    """
    if required not in {release.parser_id for release in SEC_PARSER_RELEASES}:
        raise RetiredSecParserError(
            f"SEC parser {required} is retired; submit a new job"
        )
    return required


class ChunkPayload(BaseModel):
    """Identity, position and text of one filing chunk."""

    chunk_id: str = Field(min_length=1, description="Deterministic chunk identity")
    chunk_index: int = Field(
        ge=0, description="Zero-based chunk index within a section"
    )
    chunk_content: str = Field(min_length=1, description="Raw excerpt from text")


class ChunkMetadata(BaseModel):
    """Source provenance and location of one filing chunk."""

    document_id: int = Field(description="Foreign key to the SEC Filing Document")
    document_sha256: str = Field(
        min_length=64,
        max_length=64,
        description="SHA-256 of the immutable source Document",
    )
    filing_section: FilingSection = Field(
        description="The section the chunk was extracted from"
    )
    section_path: str = Field(
        min_length=1,
        description="Deterministic structural path within the filing",
    )
    part: str | None = Field(
        description="The filing part the item belongs to, e.g. I or II"
    )
    item: str | None = Field(description="The item number from filings e.g. 1, 2, 3A")
    section_heading: str | None = Field(
        description="Section header content was extracted from"
    )
    source_anchor: str | None = Field(
        description="Anchor to source file from extraction"
    )
    document_page: list[int] | None = Field(
        description="The first and last pages the content was extracted from",
        max_length=2,
        examples=[2, 3],
    )
    start_offset: int = Field(
        ge=0,
        description="Inclusive offset within the section text identified by section_path",
    )
    end_offset: int = Field(
        gt=0,
        description="Exclusive offset within the section text identified by section_path",
    )
    chunk_content_sha256: str = Field(
        min_length=64, max_length=64, description="SHA-256 of chunk content"
    )
    filing_report_date: date | None = Field(
        default=None, description="Filing report date"
    )

    @model_validator(mode="after")
    def validate_offsets(self) -> "ChunkMetadata":
        """Ensure source offsets describe a non-empty range."""

        if self.end_offset <= self.start_offset:
            raise ValueError("end_offset must be greater than start_offset")
        return self


class RetrievalFilters(BaseModel):
    """Filters applied before embedding similarity search."""

    accession_number: str | None = None
    form_type: str | None = None
    filing_section: FilingSection | None = None


class RetrievedChunk(BaseModel):
    """A stored chunk returned by retrieval, with its score and provenance."""

    chunk_id: str
    content: str
    score: float
    document_id: int
    filing_section: FilingSection
    section_heading: str | None
    source_anchor: str | None
    source_url: str
    cik: str
    accession_number: str
    document_name: str
    form_type: str
    filing_date: date
    operation_id: UUID
    document_sha256: str
    chunking_policy_id: str
    chunking_policy_version: str
    embedding_policy_id: str
    embedding_policy_version: str
    embedding_model: str
    embedding_model_revision: str
    section_path: str
    start_offset: int
    end_offset: int
    chunk_index: int


def resolve_chunking_policy(*, policy_id: str, version: str) -> ChunkingPolicy:
    """Resolve a catalog chunking policy by its durable identity.

    Raises:
        ValueError: The catalog has no policy with this identity.
    """
    for policy in _policy_catalog().policies:
        if (policy.policy_id, policy.version) == (policy_id, version):
            return policy
    raise ValueError(f"Unsupported chunking policy: {policy_id}@{version}")


# -------------------------------------------------------------------------
# Embedding
# -------------------------------------------------------------------------


class EmbeddingPolicy(BaseModel):
    """Immutable model and vector contract for filing chunk embeddings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str = Field(description="The policy identifier")
    version: str = Field(description="Version of the policy")
    model: str = Field(description="The embedding model used")
    model_revision: str = Field(
        description="Pinned model repository revision, such as a commit hash"
    )
    embedding_dimension: int = Field(
        gt=0, description="Dimension of the embedding space"
    )
    normalization: bool = Field(description="Whether to normalize embeddings")
    query_prefix: str = Field(
        default="",
        description="Model-specific instruction prepended to retrieval queries only",
    )
    batch_size: int | None = Field(
        default=None,
        ge=1,
        description="Texts per provider call; unset uses the provider default",
    )


class _PolicyCatalog(BaseModel):
    """Reserved representation definitions, independent of today's champion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policies: tuple[ChunkingPolicy, ...] = ()
    embedding_policies: tuple[EmbeddingPolicy, ...] = ()

    @model_validator(mode="after")
    def validate_unique_identities(self) -> "_PolicyCatalog":
        for policies in (self.policies, self.embedding_policies):
            identities = [(policy.policy_id, policy.version) for policy in policies]
            if len(identities) != len(set(identities)):
                raise ValueError("Duplicate catalog policy identity")
        return self


@cache
def _policy_catalog() -> _PolicyCatalog:
    """Load local representation definitions lazily, without import-time I/O."""
    catalog = _PolicyCatalog.model_validate(
        load_yaml_mapping(Path(__file__).with_name("chunking_policies.yaml"))
    )
    policies = {(p.policy_id, p.version): p for p in catalog.policies}
    for reserved in (release.policy for release in SEC_PARSER_RELEASES):
        key = (reserved.policy_id, reserved.version)
        if policies.setdefault(key, reserved) != reserved:
            raise ValueError(f"Local catalog conflicts with {key[0]}/{key[1]}")
    return catalog.model_copy(update={"policies": tuple(policies.values())})


def resolve_embedding_policy(*, policy_id: str, version: str) -> EmbeddingPolicy:
    """Resolve a historical embedding definition by its durable identity."""
    for policy in _policy_catalog().embedding_policies:
        if (policy.policy_id, policy.version) == (policy_id, version):
            return policy
    raise ValueError(f"Unsupported embedding policy: {policy_id}@{version}")


def validate_historical_policy_definitions(
    chunking_policy: ChunkingPolicy, embedding_policy: EmbeddingPolicy
) -> None:
    """Reject changed settings under reserved historical identities.

    Unreserved identities may declare private settings. Every field of a
    reserved snapshot must equal its YAML definition, including defaulted fields.
    """
    expected_filing_parser_version(chunking_policy.policy_id, chunking_policy.version)
    historical = _policy_catalog()
    for supplied, definitions in (
        (chunking_policy, historical.policies),
        (embedding_policy, historical.embedding_policies),
    ):
        for definition in definitions:
            if (supplied.policy_id, supplied.version) == (
                definition.policy_id,
                definition.version,
            ) and supplied != definition:
                raise ValueError(
                    f"Policy {supplied.policy_id}/{supplied.version} differs from "
                    "its historical definition; use a new version for changed settings"
                )


# -------------------------------------------------------------------------
# Schemas
# -------------------------------------------------------------------------


class RegulatoryFilingCreateRequest(BaseModel):
    """Request to save one chunk with its provenance and chunking policy."""

    chunk_payload: ChunkPayload
    chunk_metadata: ChunkMetadata
    chunk_policy: ChunkingPolicy
    citation_spans: dict[str, JsonValue] | None = Field(
        default=None,
        description=(
            "Versioned filing structure projected from the parse that produced "
            "the chunk; absent when it could not be projected exactly"
        ),
    )
