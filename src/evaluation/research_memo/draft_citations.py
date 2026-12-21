"""Index and count the citation markers in a submitted memo draft.

The scan deliberately does not reuse production reference validation
(`validate_memo_references`). Production checks an accepted
`ResearchMemoOutput` after citation labels are resolved, and it stops at the
first malformed marker or unpermitted ID. An evaluation must instead record
every marker in the raw submission, including a draft the validator rejected,
with its exact field and offset, and keep broken or unterminated markers
visible. So this module walks the submitted JSON and matches marker text itself.

Only `[[passage:...]]` and `[[financial:...]]` markers cite evidence.
`[[chart:...]]` markers place a rendered chart, so the scan excludes them.
"""

import re
from collections.abc import Iterator
from typing import Literal, TypedDict

from pydantic import JsonValue

from app.services.research_jobs.research_memo import inputs, request

CHECKER_VERSION = "memo-eval-markers/v1"
"""Recorded with each count so later changes to this scan stay distinguishable."""

# Include broken and unterminated markers so validation failures remain inspectable.
_MARKER = re.compile(r"\[\[(passage|financial)(?:(?!\[\[|\]\]|\n).)*(?:\]\])?")

type CitationKind = Literal["passage", "financial"]


class Citation(TypedDict):
    """One literal marker, where it appears, and the evidence ID it resolves to."""

    field: str
    offset: int
    raw: str
    kind: CitationKind
    resolved_id: str | None


class ReferenceCount(TypedDict):
    """Distinct markers of one kind, and how many of them resolve."""

    valid: int
    distinct: int


def citation_index(
    draft: JsonValue, sec: request.SecProjection, memo_input: inputs.MemoInput
) -> list[Citation]:
    """Index every marker in the draft against this source's allowed evidence.

    A passage marker may cite a memo-wide label, which resolves through the SEC
    projection. A marker resolves only when it is well formed and its ID is
    allowed for this input; otherwise its `resolved_id` is None.
    """
    allowed = {
        "passage": {str(key) for key in memo_input.allowed_passages},
        "financial": {str(key) for key in memo_input.allowed_financial_evidence},
    }
    found: list[Citation] = []
    for field, value in _text_fields(draft):
        for match in _MARKER.finditer(value):
            raw = match[0]
            kind: CitationKind = "passage" if match[1] == "passage" else "financial"
            identifier = raw.removeprefix(f"[[{kind}:").removesuffix("]]")
            canonical = (
                str(sec.passage_id_by_label.get(identifier, identifier))
                if kind == "passage"
                else identifier
            )
            resolved = (
                canonical.lower()
                if raw == f"[[{kind}:{identifier}]]"
                and canonical.lower() in allowed[kind]
                else None
            )
            found.append(
                Citation(
                    field=field,
                    offset=match.start(),
                    raw=raw,
                    kind=kind,
                    resolved_id=resolved,
                )
            )
    return found


def reference_counts(
    citations: list[Citation],
) -> dict[CitationKind, ReferenceCount]:
    """Count distinct marker texts of each kind, and those that resolve."""
    counts: dict[CitationKind, ReferenceCount] = {}
    for kind in ("passage", "financial"):
        markers = [c for c in citations if c["kind"] == kind]
        counts[kind] = ReferenceCount(
            valid=len({c["raw"] for c in markers if c["resolved_id"] is not None}),
            distinct=len({c["raw"] for c in markers}),
        )
    return counts


def _text_fields(value: JsonValue, path: str = "") -> Iterator[tuple[str, str]]:
    """Walk every text field in the raw submission, with its JSON path."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for index, element in enumerate(value):
            yield from _text_fields(element, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, element in value.items():
            yield from _text_fields(element, f"{path}.{key}" if path else key)
