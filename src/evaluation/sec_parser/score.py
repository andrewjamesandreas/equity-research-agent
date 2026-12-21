"""Score a production filing representation against independent source labels."""

from collections import Counter, defaultdict
from hashlib import sha256
from typing import NamedTuple, TypedDict

from app.services.documents.sec_edgar import chunker, filing_parsers
from app.services.documents.regulatory_filings import policies

# Raise when `evaluate` or `findings` returns different results for the same
# parser output. Records compare directly only under the same scorer version.
SCORER_VERSION = 1


class Score(TypedDict):
    error: str | None
    paths: list[str]
    chunks: int
    offsets_verified: int
    invalid_offsets: list[str]
    duplicate_positions: list[str]
    duplicate_sections: list[str]
    empty: bool
    missing_items: list[str]
    unexpected_items: list[str]
    wrong_order: bool
    recovered_items: int
    expected_items: int
    placed_probes: int
    expected_probes: int
    missing_probes: list[str]
    misassigned_probes: dict[str, list[str]]


class _ChunkCheck(NamedTuple):
    invalid_offsets: list[str]
    duplicate_positions: list[str]
    # Whitespace-normalised chunk text by section path.
    text_by_path: dict[str, list[str]]


class _Placement(NamedTuple):
    placed: int
    missing: list[str]
    misassigned: dict[str, list[str]]


class _Outline(NamedTuple):
    missing: list[str]
    unexpected: list[str]
    wrong_order: bool
    recovered: int


def evaluate(
    raw: bytes,
    form: str,
    policy: policies.ChunkingPolicy,
    probes: dict[str, list[str]],
    *,
    expected: list[str] | None,
    ordered: bool,
) -> Score:
    """Verify emitted chunks, then find each source probe in its intended Item."""
    digest = sha256(raw).hexdigest()
    try:
        document, chunks = chunker.parse_and_chunk(
            raw.decode("utf-8"),
            form_type=form,
            policy=policy,
            context=chunker.ChunkingContext(1, digest, None),
        )
    except Exception as exc:
        # Each verified filing is a separate benchmark case.
        return _failed_score(exc, probes, expected)
    paths = [section.path for section in document.sections]
    check = _check_chunks(document, chunks, digest)
    placement = _place_probes(probes, check.text_by_path)
    outline = _compare_outline(paths, expected, ordered=ordered)
    return Score(
        error=None,
        paths=paths,
        chunks=len(chunks),
        offsets_verified=len(chunks) - len(check.invalid_offsets),
        invalid_offsets=check.invalid_offsets,
        duplicate_positions=check.duplicate_positions,
        duplicate_sections=[p for p, n in Counter(paths).items() if n > 1],
        empty=not chunks,
        missing_items=outline.missing,
        unexpected_items=outline.unexpected,
        wrong_order=outline.wrong_order,
        recovered_items=outline.recovered,
        expected_items=len(set(expected or ())),
        expected_probes=_probe_count(probes),
        placed_probes=placement.placed,
        missing_probes=placement.missing,
        misassigned_probes=placement.misassigned,
    )


def is_exact_outline(result: Score) -> bool:
    """Whether the recovered outline matches its label exactly, in order where labelled."""
    return not (
        result["missing_items"]
        or result["unexpected_items"]
        or result["duplicate_sections"]
        or result["wrong_order"]
    )


def _failed_score(
    exc: Exception, probes: dict[str, list[str]], expected: list[str] | None
) -> Score:
    """Score a filing the parser could not process: every label is missed."""
    message = str(exc).partition("\n")[0][:240]
    return Score(
        error=f"{type(exc).__name__}: {message}",
        paths=[],
        chunks=0,
        offsets_verified=0,
        invalid_offsets=[],
        duplicate_positions=[],
        duplicate_sections=[],
        empty=False,
        missing_items=list(expected or ()),
        unexpected_items=[],
        wrong_order=False,
        recovered_items=0,
        expected_items=len(expected or ()),
        placed_probes=0,
        expected_probes=_probe_count(probes),
        missing_probes=[
            _probe_key(path, passage)
            for path, passages in probes.items()
            for passage in passages
        ],
        misassigned_probes={},
    )


def _check_chunks(
    document: filing_parsers.ParsedDocument,
    chunks: list[policies.RegulatoryFilingCreateRequest],
    digest: str,
) -> _ChunkCheck:
    sections: dict[str, list[str]] = defaultdict(list)
    for section in document.sections:
        sections[section.path].append(section.text)
    positions: Counter[str] = Counter()
    invalid_offsets = []
    text_by_path: dict[str, list[str]] = defaultdict(list)
    for chunk in chunks:
        meta, payload = chunk.chunk_metadata, chunk.chunk_payload
        path, text = meta.section_path, payload.chunk_content
        position = f"{path}/{payload.chunk_index}"
        positions[position] += 1
        # A repeated path may match a slice of any of its occurrences.
        if not (
            any(
                0 <= meta.start_offset < meta.end_offset <= len(original)
                and original[meta.start_offset : meta.end_offset] == text
                for original in sections.get(path, ())
            )
            and meta.document_sha256 == digest
            and meta.chunk_content_sha256 == sha256(text.encode()).hexdigest()
        ):
            invalid_offsets.append(position)
        text_by_path[path].append(" ".join(text.split()))
    return _ChunkCheck(
        invalid_offsets=invalid_offsets,
        duplicate_positions=[p for p, n in positions.items() if n > 1],
        text_by_path=text_by_path,
    )


def _place_probes(
    probes: dict[str, list[str]], text_by_path: dict[str, list[str]]
) -> _Placement:
    missing = []
    misassigned = {}
    placed = 0
    for path, passages in probes.items():
        for passage in passages:
            needle = " ".join(passage.split())
            if any(needle in part for part in text_by_path.get(path, ())):
                placed += 1
                continue
            elsewhere = sorted(
                item
                for item, parts in text_by_path.items()
                if any(needle in part for part in parts)
            )
            if elsewhere:
                misassigned[_probe_key(path, passage)] = elsewhere
            else:
                missing.append(_probe_key(path, passage))
    return _Placement(placed=placed, missing=missing, misassigned=misassigned)


def _compare_outline(
    paths: list[str], expected: list[str] | None, *, ordered: bool
) -> _Outline:
    observed = set(paths)
    wanted = set(expected or ())
    return _Outline(
        missing=sorted(wanted - observed),
        unexpected=sorted(observed - wanted) if expected is not None else [],
        wrong_order=ordered
        and expected is not None
        and [p for p in paths if p in wanted] != [p for p in expected if p in observed],
        recovered=len(wanted & observed),
    )


def _probe_count(probes: dict[str, list[str]]) -> int:
    return sum(map(len, probes.values()))


def _probe_key(path: str, passage: str) -> str:
    return f"{path} | {passage}"


def findings(result: Score) -> list[str]:
    """Stable failure identities detect regressions even in already failing filings."""
    failures = []
    if result["error"]:
        failures.append(f"parser_error: {result['error']}")
    for flag in ("empty", "wrong_order"):
        if result[flag]:
            failures.append(flag)
    for key in (
        "missing_items",
        "unexpected_items",
        "missing_probes",
        "misassigned_probes",
        "invalid_offsets",
        "duplicate_positions",
        "duplicate_sections",
    ):
        failures.extend(f"{key}: {detail}" for detail in result[key])
    return sorted(failures)
