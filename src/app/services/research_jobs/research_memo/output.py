"""Model-authored memo content and its versioned inline evidence references.

The output models carry no application-owned citation provenance. Reference
validation checks evidence identities without judging semantic support.
"""

import re
from collections.abc import Iterable, Iterator, Set
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.contract_types import NonBlankText
from app.services.research_jobs.research_memo.charts import (
    MemoChartSpec,
    ResolvedMemoChart,
    parse_chart_specs,
)


class _MemoModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Assumption(_MemoModel):
    """A premise whose uncertainty and influence are explained in natural prose."""

    premise: NonBlankText
    basis: NonBlankText
    uncertainty: NonBlankText
    implications: NonBlankText


class ResearchRating(StrEnum):
    """Ordinal business impact or uncertainty, without a numeric score."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RankedResearchBacklogItem(_MemoModel):
    """A material follow-up question; its position supplies the ordinal rank."""

    question: NonBlankText
    impact: ResearchRating
    uncertainty: ResearchRating
    rationale: NonBlankText
    evidence_needed: NonBlankText
    possible_implications: NonBlankText


def rank_research_backlog(
    items: Iterable[RankedResearchBacklogItem],
) -> list[RankedResearchBacklogItem]:
    """Return impact-first, uncertainty-second ordering without mutating input.

    Both ratings descend from high to low; equal ratings retain input order.
    """
    ratings = {ResearchRating.LOW: 0, ResearchRating.MEDIUM: 1, ResearchRating.HIGH: 2}
    return sorted(
        items,
        key=lambda item: (ratings[item.impact], ratings[item.uncertainty]),
        reverse=True,
    )


class MemoDraft(_MemoModel):
    """A prose memo with explicit assumptions; an empty assumption list is valid."""

    model_config = ConfigDict(title="ResearchMemoOutput")

    research_memo: NonBlankText
    assumptions: list[Assumption]
    ranked_research_backlog: list[RankedResearchBacklogItem]

    @field_validator("ranked_research_backlog")
    @classmethod
    def order_backlog(
        cls, items: list[RankedResearchBacklogItem]
    ) -> list[RankedResearchBacklogItem]:
        """Apply deterministic ranking when accepting model-authored content."""
        return rank_research_backlog(items)


class ChartMemoDraft(MemoDraft):
    """A single memo submission with optional specifications for inline financial charts."""

    model_config = ConfigDict(title="ChartMemoDraft")
    charts: tuple[MemoChartSpec, ...] = ()

    @field_validator("charts", mode="before")
    @classmethod
    def accept_optional_specs(cls, value: object) -> tuple[MemoChartSpec, ...]:
        """Isolate malformed chart entries before validating any memo prose."""
        return parse_chart_specs(value)


class ResearchMemoOutput(MemoDraft):
    """Validated memo prose together with its application-resolved financial charts."""

    charts: tuple[ResolvedMemoChart, ...] = Field(
        default=(), exclude_if=lambda values: not values
    )


def within_output_cap(output: ResearchMemoOutput, max_output_bytes: int) -> bool:
    """Whether the serialised UTF-8 output fits the saved output-byte cap."""
    return len(output.model_dump_json().encode("utf-8")) <= max_output_bytes


_MARKER = re.compile(
    r"\[\[passage:([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\]\]"
)

MEMO_REFERENCE_VALIDATOR_VERSION = "memo-references/v2"
_MEMO_MARKER_START = re.compile(r"\[\[(passage|financial)")
_MEMO_MARKER = re.compile(
    r"\[\[(passage|financial):([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\]\]"
)


class MemoReferenceError(ValueError):
    """A reference error at a zero-based Unicode text offset."""

    def __init__(self, *, field_path: str, offset: int, reason: str) -> None:
        self.field_path = field_path
        self.offset = offset
        super().__init__(f"{field_path}, character {offset}: {reason}")


@dataclass(frozen=True)
class MemoReferences:
    """Application-derived identities in first-appearance order per namespace."""

    cited_passage_ids: tuple[UUID, ...]
    cited_financial_ids: tuple[UUID, ...]


def _text_fields(output: ResearchMemoOutput) -> Iterator[tuple[str, str]]:
    yield "research_memo", output.research_memo
    for index, assumption in enumerate(output.assumptions):
        for field in ("premise", "basis", "uncertainty", "implications"):
            yield f"assumptions[{index}].{field}", getattr(assumption, field)
    for index, item in enumerate(output.ranked_research_backlog):
        for field in (
            "question",
            "rationale",
            "evidence_needed",
            "possible_implications",
        ):
            yield f"ranked_research_backlog[{index}].{field}", getattr(item, field)


def validate_memo_references(
    output: ResearchMemoOutput,
    *,
    permitted_passage_ids: Set[UUID],
    permitted_financial_ids: Set[UUID],
    validator_version: str,
) -> MemoReferences:
    """Check SEC and financial markers using the explicitly selected v2 rules.

    Scan memo, assumptions, then sorted Research Backlog in their saved order.
    The literal ``[[passage`` and ``[[financial`` prefixes are reserved even
    inside Markdown code blocks. Each hyphenated UUID must belong to the supplied
    allowed set for its namespace. No citation is mandatory; unused evidence is
    allowed. There is no I/O, text mutation, or semantic support judgment.

    Returns:
        Unique cited identities in first-appearance order within each namespace.

    Raises:
        ValueError: If the selected validator version is unsupported.
        MemoReferenceError: At the first malformed marker or unpermitted ID,
            including its field path and zero-based Unicode character offset.
    """
    if validator_version != MEMO_REFERENCE_VALIDATOR_VERSION:
        raise ValueError(f"Unsupported memo reference validator: {validator_version}")

    permitted_ids = {
        "passage": permitted_passage_ids,
        "financial": permitted_financial_ids,
    }
    cited_ids: dict[str, dict[UUID, None]] = {"passage": {}, "financial": {}}
    for field_path, text in _text_fields(output):
        for start in _MEMO_MARKER_START.finditer(text):
            kind = start.group(1)
            marker = _MEMO_MARKER.match(text, start.start())
            if marker is None:
                raise MemoReferenceError(
                    field_path=field_path,
                    offset=start.start(),
                    reason=f"Malformed {kind} marker; expected [[{kind}:<uuid>]] "
                    "with a hyphenated UUID.",
                )
            identity = UUID(marker.group(2))
            if identity not in permitted_ids[kind]:
                raise MemoReferenceError(
                    field_path=field_path,
                    offset=start.start(),
                    reason=f"{kind.capitalize()} {identity} is outside the "
                    f"permitted {kind} evidence set.",
                )
            cited_ids[kind][identity] = None
    return MemoReferences(
        cited_passage_ids=tuple(cited_ids["passage"]),
        cited_financial_ids=tuple(cited_ids["financial"]),
    )


def validate_filings_only_memo_references(
    output: ResearchMemoOutput,
    permitted_passage_ids: Set[UUID],
    *,
    validator_version: str,
) -> MemoReferences:
    """Check owned SEC citations and reject financial citations and chart markers."""
    for field_path, text in _text_fields(output):
        offset = text.find("[[chart:")
        if offset >= 0:
            raise MemoReferenceError(
                field_path=field_path,
                offset=offset,
                reason="Chart markers require selected financial evidence.",
            )
    references = validate_memo_references(
        output,
        permitted_passage_ids=permitted_passage_ids,
        permitted_financial_ids=frozenset(),
        validator_version=validator_version,
    )
    if _MARKER.search(output.research_memo) is None:
        raise MemoReferenceError(
            field_path="research_memo",
            offset=0,
            reason="Cite at least one supplied SEC passage in the memo body.",
        )
    return references
