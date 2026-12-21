"""Typed cohort reports and the rules for comparing two parser measurements."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, NamedTuple, TypedDict

from pydantic import BaseModel, ConfigDict, JsonValue


class FindingChanges(TypedDict):
    """Findings one filing gained and lost compared with a reference."""

    new: list[str]
    resolved: list[str]


class ReferenceComparison(BaseModel):
    """A standalone replay's comparison with a reference report."""

    reference_revision: str
    reference_policy: dict[str, JsonValue]
    changes: dict[str, FindingChanges]


class Comparability(NamedTuple):
    """The inputs two measurements must share before they are compared.

    `filings` is one digest for a cohort report, or digests by cohort for a run.
    """

    scorer_version: int | None
    filings: str | Mapping[str, str] | None


def require_comparable(before: Comparability, after: Comparability) -> None:
    """Raise ValueError unless both measurements share every `Comparability` input."""
    for label, old, new in zip(Comparability._fields, before, after, strict=True):
        if old != new:
            raise ValueError(f"Cannot compare runs with different {label}")


class CohortReport(BaseModel):
    """Scores of one cohort, labelled with the inputs that decide them.

    The final holdout has only `summary`; a findings reference has no `summary`.
    `comparison` is per-filing changes in a checkpoint, a `ReferenceComparison`
    in a standalone replay.
    """

    model_config = ConfigDict(frozen=True)

    format: Literal[1] = 1
    corpus_sha256: str
    parser_sha256: str
    # Runs recorded before scorer versions existed carry a scorer file hash instead.
    scorer_version: int | None = None
    tiktoken_version: str
    policy: dict[str, JsonValue]
    findings: dict[str, list[str]] | None = None
    summary: dict[str, dict[str, int]] | None = None
    filings: dict[str, dict[str, JsonValue]] | None = None
    revision: str | None = None
    comparison: dict[str, FindingChanges] | ReferenceComparison | None = None

    @property
    def headline(self) -> dict[str, int]:
        """Totals across the cohort. Raises ValueError for a findings reference."""
        if self.summary is None:
            raise ValueError("A findings reference has no cohort totals")
        return self.summary["all"]

    @property
    def comparability(self) -> Comparability:
        """The inputs another report must share to be compared with this one."""
        return Comparability(self.scorer_version, self.corpus_sha256)

    @property
    def finding_changes(self) -> dict[str, FindingChanges]:
        """Per-filing changes from either kind of `comparison`."""
        if isinstance(self.comparison, ReferenceComparison):
            return self.comparison.changes
        return self.comparison or {}

    def reference(self) -> "CohortReport":
        """Return the findings reference later replays compare with."""
        return self.model_copy(
            update={"summary": None, "filings": None, "comparison": None}
        )

    def to_json(self) -> dict[str, JsonValue]:
        """Stored form. Omits absent parts so stored keys and their order are unchanged."""
        stored = self.model_dump(mode="json")
        return {key: value for key, value in stored.items() if value is not None}


def compare_to_reference(
    reference: CohortReport, candidate: CohortReport
) -> dict[str, FindingChanges]:
    """Return the findings each filing gained or lost.

    Raises:
        ValueError: Either side lacks per-filing findings, or they cover different filings.
    """
    before, after = reference.findings, candidate.findings
    if before is None or after is None:
        raise ValueError("Comparison needs per-filing findings on both sides")
    if before.keys() != after.keys():
        raise ValueError("Reference and candidate contain different accessions")
    changes = {}
    for accession, found in after.items():
        added = sorted(set(found) - set(before[accession]))
        removed = sorted(set(before[accession]) - set(found))
        if added or removed:
            changes[accession] = FindingChanges(new=added, resolved=removed)
    return changes


def has_new_findings(changes: Mapping[str, FindingChanges]) -> bool:
    """Whether any filing gained a finding, even if it also resolved another."""
    return any(change["new"] for change in changes.values())


class VerdictKind(StrEnum):
    """The question a comparison answered. Both store the same `Verdict.label`."""

    NEW_TRAINING_FINDINGS = "a training filing gained a finding"
    WORSE_HOLDOUT_SCORECARD = "the holdout scorecard got worse"


@dataclass(frozen=True)
class Verdict:
    """Whether a parser change regressed, and by which rule."""

    kind: VerdictKind
    regression: bool

    @property
    def label(self) -> str:
        return "regression" if self.regression else "no regression"
