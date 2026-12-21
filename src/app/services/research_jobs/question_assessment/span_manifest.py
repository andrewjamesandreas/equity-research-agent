"""Freeze exact source spans and render one annotated copy of selected evidence."""

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from pydantic import JsonValue, TypeAdapter

from app.services.documents.sec_edgar import chunk_citation_spans
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    SelectedEvidenceSource,
)


SEGMENTATION_VERSION = "span-segmentation/v1"
_ABBREVIATIONS = frozenset(
    {
        "co.",
        "corp.",
        "dr.",
        "e.g.",
        "fig.",
        "i.e.",
        "inc.",
        "ltd.",
        "mr.",
        "mrs.",
        "ms.",
        "no.",
        "prof.",
        "u.k.",
        "u.s.",
        "vs.",
    }
)
_CONTEXT_KINDS = frozenset({"table_header", "unit", "footnote", "nearby_text"})
_STRUCTURAL_KINDS = frozenset(
    {
        "table_header",
        "table_row",
        "unit",
        "footnote",
        "nearby_text",
        "table_fragment",
        "context_fragment",
    }
)


class SpanManifestPreparationError(chunk_citation_spans.SpanPreparationError):
    """A frozen span view cannot be prepared or reused safely."""


@dataclass(frozen=True, slots=True)
class SpanSource:
    """Saved identity and coordinate space for one selected chunk."""

    evidence_ref: str
    chunk_id: str
    operation_id: str
    document_id: int
    document_sha256: str
    chunk_sha256: str
    section_path: str
    start_offset: int
    end_offset: int
    structural_version: str


@dataclass(frozen=True, slots=True)
class FrozenSpan:
    """One contiguous original chunk slice, selectable only when complete."""

    span_id: str
    evidence_ref: str
    start_offset: int
    end_offset: int
    text: str
    kind: str
    selectable: bool
    table_indexes: tuple[int, ...] = ()
    row_index: int | None = None
    context_span_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FrozenSpanManifest:
    """Versioned source mapping used for saved replay without resegmentation."""

    segmentation_version: str
    source_snapshot_digest: str
    sources: tuple[SpanSource, ...]
    spans: tuple[FrozenSpan, ...]
    digest: str


@dataclass(frozen=True)
class PreparedCitationInput:
    """Frozen model view and identity of the original selected evidence."""

    model_visible_input: str
    model_visible_digest: str
    source_snapshot_digest: str
    manifest: FrozenSpanManifest


def prepare_span_input(
    question_input: QuestionAssessmentInput,
    citation_spans: Mapping[str, chunk_citation_spans.ChunkCitationSpans],
) -> PreparedCitationInput:
    """Prepare exact spans from frozen evidence and supplied verified citation spans.

    The caller projects each chunk's citation spans from saved checksum-verified HTML before
    this pure boundary. Missing or incompatible projections fail before a model
    call; this function never acquires filings or changes selected evidence.
    """
    expected = {item.evidence_ref for item in question_input.evidence}
    if len(expected) != len(question_input.evidence) or set(citation_spans) != expected:
        raise SpanManifestPreparationError(
            "Every selected chunk requires verified citation spans"
        )
    sources = tuple(
        _source_identity(
            item.evidence_ref,
            item.source,
            structural_version=citation_spans[item.evidence_ref].version,
        )
        for item in question_input.evidence
    )
    spans_by_source = {
        item.evidence_ref: _chunk_spans(
            item.evidence_ref, item.source, citation_spans[item.evidence_ref]
        )
        for item in question_input.evidence
    }
    manifest = FrozenSpanManifest(
        segmentation_version=SEGMENTATION_VERSION,
        source_snapshot_digest=question_input.content_digest,
        sources=sources,
        spans=tuple(
            span
            for item in question_input.evidence
            for span in spans_by_source[item.evidence_ref]
        ),
        digest="",
    )
    manifest = replace(manifest, digest=_manifest_digest(manifest))
    rendered = render_span_manifest(question_input, manifest)
    return PreparedCitationInput(
        model_visible_input=rendered,
        model_visible_digest=sha256(rendered.encode("utf-8")).hexdigest(),
        source_snapshot_digest=question_input.content_digest,
        manifest=manifest,
    )


@dataclass(frozen=True, slots=True)
class _DraftSpan:
    start: int
    end: int
    kind: str
    selectable: bool
    table_indexes: tuple[int, ...] = ()
    row_index: int | None = None


def _chunk_spans(
    evidence_ref: str,
    source: SelectedEvidenceSource,
    citation_spans: chunk_citation_spans.ChunkCitationSpans,
) -> tuple[FrozenSpan, ...]:
    structural = _validated_structure(source, citation_spans)
    drafts = _draft_spans(source, structural, citation_spans.table_ranges)
    spans = _numbered_spans(evidence_ref, source, drafts)
    return _with_table_context(spans)


def _validated_structure(
    source: SelectedEvidenceSource,
    citation_spans: chunk_citation_spans.ChunkCitationSpans,
) -> tuple[_DraftSpan, ...]:
    _require_matching_structure(source, citation_spans)
    table_ranges = _verified_table_ranges(source, citation_spans.table_ranges)
    grouped = _grouped_structural_spans(source, citation_spans.spans, table_ranges)
    drafts = tuple(
        _merged_draft(start, end, records)
        for (start, end), records in sorted(grouped.items())
    )
    _require_no_overlap(drafts)
    return drafts


def _require_matching_structure(
    source: SelectedEvidenceSource,
    citation_spans: chunk_citation_spans.ChunkCitationSpans,
) -> None:
    if (
        citation_spans.version not in chunk_citation_spans.SUPPORTED_VERSIONS
        or citation_spans.document_sha256 != source.document_sha256
        or citation_spans.chunk_sha256 != source.chunk_content_sha256
        or citation_spans.section_path != source.section_path
    ):
        raise SpanManifestPreparationError(
            "Saved filing structure differs from selected evidence"
        )


def _verified_table_ranges(
    source: SelectedEvidenceSource,
    table_ranges: Iterable[chunk_citation_spans.StructuralTableRange],
) -> list[chunk_citation_spans.StructuralTableRange]:
    """Return table ranges in chunk order, rejecting invalid or overlapping ones."""
    ordered = sorted(table_ranges, key=lambda item: item.start)
    if any(
        item.start < 0 or item.start >= item.end or item.end > len(source.content)
        for item in ordered
    ) or any(left.end > right.start for left, right in zip(ordered, ordered[1:])):
        raise SpanManifestPreparationError(
            "Table block range differs from original chunk"
        )
    return ordered


def _grouped_structural_spans(
    source: SelectedEvidenceSource,
    spans: Iterable[chunk_citation_spans.StructuralSpan],
    table_ranges: Sequence[chunk_citation_spans.StructuralTableRange],
) -> dict[tuple[int, int], list[chunk_citation_spans.StructuralSpan]]:
    """Group verified spans by range, rejecting text or table mismatches."""
    grouped: dict[tuple[int, int], list[chunk_citation_spans.StructuralSpan]] = (
        defaultdict(list)
    )
    for span in spans:
        if (
            span.kind not in _STRUCTURAL_KINDS
            or span.start < 0
            or span.end > len(source.content)
            or span.start >= span.end
            or source.content[span.start : span.end] != span.text
        ):
            raise SpanManifestPreparationError(
                "Structural span differs from original chunk text"
            )
        if span.kind in {"table_header", "table_row", "table_fragment"} and not any(
            item.table_index == span.table_index
            and item.start <= span.start
            and span.end <= item.end
            for item in table_ranges
        ):
            raise SpanManifestPreparationError(
                "Table span lacks its verified block range"
            )
        grouped[(span.start, span.end)].append(span)
    return grouped


def _merged_draft(
    start: int, end: int, records: Sequence[chunk_citation_spans.StructuralSpan]
) -> _DraftSpan:
    """Merge records sharing one range, rejecting conflicting kinds or rows."""
    kinds = {record.kind for record in records}
    if len(kinds) > 1:
        if kinds == {"nearby_text", "unit"}:
            kind = "unit"
        elif kinds == {"nearby_text", "footnote"}:
            kind = "footnote"
        else:
            raise SpanManifestPreparationError(
                "Conflicting structural kinds share one range"
            )
    else:
        kind = records[0].kind
    if len({record.row_index for record in records}) > 1:
        raise SpanManifestPreparationError(
            "Conflicting table row identities share one range"
        )
    return _DraftSpan(
        start=start,
        end=end,
        kind=kind,
        selectable=kind not in {"table_fragment", "context_fragment"},
        table_indexes=tuple(sorted({record.table_index for record in records})),
        row_index=records[0].row_index,
    )


def _require_no_overlap(drafts: Sequence[_DraftSpan]) -> None:
    if any(left.end > right.start for left, right in zip(drafts, drafts[1:])):
        raise SpanManifestPreparationError("Structural spans overlap in original chunk")


def _draft_spans(
    source: SelectedEvidenceSource,
    structural: Iterable[_DraftSpan],
    table_ranges: tuple[chunk_citation_spans.StructuralTableRange, ...],
) -> list[_DraftSpan]:
    """Interleave prose outside tables with the structural spans, in chunk order."""
    drafts: list[_DraftSpan] = []
    cursor = 0
    for span in structural:
        drafts.extend(
            _prose_outside_tables(
                source.content,
                cursor,
                span.start,
                chunk_start=source.start_offset,
                table_ranges=table_ranges,
            )
        )
        drafts.append(span)
        cursor = span.end
    drafts.extend(
        _prose_outside_tables(
            source.content,
            cursor,
            len(source.content),
            chunk_start=source.start_offset,
            table_ranges=table_ranges,
        )
    )
    return drafts


def _prose_outside_tables(
    content: str,
    start: int,
    end: int,
    *,
    chunk_start: int,
    table_ranges: tuple[chunk_citation_spans.StructuralTableRange, ...],
) -> list[_DraftSpan]:
    boundaries = {start, end}
    for table in table_ranges:
        if start < table.start < end:
            boundaries.add(table.start)
        if start < table.end < end:
            boundaries.add(table.end)
    ordered = sorted(boundaries)
    drafts = []
    for left, right in zip(ordered, ordered[1:]):
        if not any(
            table.start <= left and right <= table.end for table in table_ranges
        ):
            drafts.extend(_prose_spans(content, left, right, chunk_start=chunk_start))
    return drafts


def _prose_spans(
    content: str, start: int, end: int, *, chunk_start: int
) -> list[_DraftSpan]:
    spans = []
    cursor = start
    first_text_start = next(
        (index for index in range(start, end) if not content[index].isspace()), end
    )
    while cursor < end:
        while cursor < end and content[cursor].isspace():
            cursor += 1
        if cursor >= end:
            break
        sentence_start = cursor
        terminated = False
        while cursor < end:
            char = content[cursor]
            after = cursor + 1
            if (
                char in ".!?"
                and (after == end or content[after].isspace())
                and (
                    char != "."
                    or not _abbreviation_before(content, cursor, sentence_start)
                )
            ):
                cursor = after
                terminated = True
                break
            cursor += 1
        sentence_end = cursor
        complete = terminated and not (
            start == 0 and sentence_start == first_text_start and chunk_start > 0
        )
        spans.append(
            _DraftSpan(
                start=sentence_start,
                end=sentence_end,
                kind="sentence" if complete else "prose_fragment",
                selectable=complete,
            )
        )
    return spans


def _abbreviation_before(text: str, period: int, start: int) -> bool:
    token_start = period
    while token_start > start and (
        text[token_start - 1].isalpha() or text[token_start - 1] == "."
    ):
        token_start -= 1
    token = text[token_start : period + 1]
    return token.casefold() in _ABBREVIATIONS or (
        len(token) == 2 and token[0].isupper()
    )


def _numbered_spans(
    evidence_ref: str, source: SelectedEvidenceSource, drafts: Iterable[_DraftSpan]
) -> tuple[FrozenSpan, ...]:
    """Assign IDs {evidence_ref}-S{n}, numbered from 1 in draft order."""
    return tuple(
        FrozenSpan(
            span_id=f"{evidence_ref}-S{index}",
            evidence_ref=evidence_ref,
            start_offset=draft.start,
            end_offset=draft.end,
            text=source.content[draft.start : draft.end],
            kind=draft.kind,
            selectable=draft.selectable,
            table_indexes=draft.table_indexes,
            row_index=draft.row_index,
        )
        for index, draft in enumerate(drafts, start=1)
    )


def _with_table_context(spans: tuple[FrozenSpan, ...]) -> tuple[FrozenSpan, ...]:
    """Link each table row to the selectable context spans of its tables."""
    context: dict[int, list[str]] = defaultdict(list)
    for span in spans:
        if span.selectable and span.kind in _CONTEXT_KINDS:
            for table_index in span.table_indexes:
                context[table_index].append(span.span_id)
    return tuple(
        replace(span, context_span_ids=_row_context_links(span, context))
        if span.kind == "table_row"
        else span
        for span in spans
    )


def _row_context_links(
    row: FrozenSpan, context: Mapping[int, Sequence[str]]
) -> tuple[str, ...]:
    links: list[str] = []
    for table_index in row.table_indexes:
        for linked in context.get(table_index, ()):
            if linked != row.span_id and linked not in links:
                links.append(linked)
    return tuple(links)


def render_span_manifest(
    question_input: QuestionAssessmentInput, manifest: FrozenSpanManifest
) -> str:
    """Render the saved manifest without invoking current segmentation rules."""
    spans_by_source = {
        item.evidence_ref: tuple(
            span for span in manifest.spans if span.evidence_ref == item.evidence_ref
        )
        for item in question_input.evidence
    }
    visible = question_input.model_dump(
        mode="json", exclude={"evidence", "content_digest"}
    )
    visible["evidence"] = [
        {
            "evidence_ref": item.evidence_ref,
            "rrf_score": item.rrf_score,
            **_render_source(item.source, spans_by_source[item.evidence_ref]),
        }
        for item in question_input.evidence
    ]
    return json.dumps(
        visible, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _render_source(
    source: SelectedEvidenceSource, spans: tuple[FrozenSpan, ...]
) -> dict:
    segments = []
    cursor = 0
    for span in spans:
        if cursor < span.start_offset:
            segments.append(
                {
                    "kind": "non_selectable_structure",
                    "selectable": False,
                    "text": source.content[cursor : span.start_offset],
                }
            )
        segments.append(
            {
                "span_id": span.span_id,
                "kind": span.kind,
                "selectable": span.selectable,
                "text": span.text,
                "context_span_ids": span.context_span_ids,
            }
        )
        cursor = span.end_offset
    if cursor < len(source.content):
        segments.append(
            {
                "kind": "non_selectable_structure",
                "selectable": False,
                "text": source.content[cursor:],
            }
        )
    return {
        "source": source.model_dump(mode="json", exclude={"content"}),
        "segments": segments,
    }


def saved_span_input(prepared: PreparedCitationInput) -> dict[str, JsonValue]:
    """Retain the exact rendered view and manifest used for one model call."""
    return {
        "model_visible_input": prepared.model_visible_input,
        "model_visible_digest": prepared.model_visible_digest,
        "source_snapshot_digest": prepared.source_snapshot_digest,
        "manifest": TypeAdapter(FrozenSpanManifest).dump_python(
            prepared.manifest, mode="json"
        ),
    }


def recover_span_input(
    snapshot: dict[str, JsonValue],
    question_input: QuestionAssessmentInput,
    *,
    manifest_digest: str | None = None,
) -> PreparedCitationInput:
    """Recover and verify saved span input without running current segmentation.

    Args:
        snapshot: Saved span input from `saved_span_input`.
        question_input: The question input the span input was rendered from.
        manifest_digest: When given, the digest the recovered manifest must
            have, such as an evaluation fixture's pin.

    Raises:
        SpanManifestPreparationError: The snapshot is invalid, differs from the
            question input, or its manifest differs from the pinned digest.
    """
    try:
        manifest = TypeAdapter(FrozenSpanManifest).validate_python(snapshot["manifest"])
        visible = snapshot["model_visible_input"]
        visible_digest = snapshot["model_visible_digest"]
        source_digest = snapshot["source_snapshot_digest"]
    except (KeyError, ValueError, TypeError) as exc:
        raise SpanManifestPreparationError("Saved span input is invalid") from exc
    if (
        not isinstance(visible, str)
        or not isinstance(visible_digest, str)
        or not isinstance(source_digest, str)
    ):
        raise SpanManifestPreparationError("Saved span input has invalid fields")
    if (
        sha256(visible.encode("utf-8")).hexdigest() != visible_digest
        or source_digest != question_input.content_digest
        or visible != render_span_manifest(question_input, manifest)
    ):
        raise SpanManifestPreparationError(
            "Saved rendered span input differs from its snapshot"
        )
    verify_span_manifest(manifest, question_input)
    if manifest_digest is not None and manifest.digest != manifest_digest:
        raise SpanManifestPreparationError(
            "Prepared span manifest differs from its pinned digest"
        )
    return PreparedCitationInput(visible, visible_digest, source_digest, manifest)


def verify_span_manifest(
    manifest: FrozenSpanManifest,
    question_input: QuestionAssessmentInput,
    *,
    segmentation_version: str = SEGMENTATION_VERSION,
) -> None:
    """Verify saved identities and exact slices without splitting them again."""
    if len(manifest.sources) != len(question_input.evidence) or any(
        source.structural_version not in chunk_citation_spans.SUPPORTED_VERSIONS
        for source in manifest.sources
    ):
        raise SpanManifestPreparationError("Saved span source version is unsupported")
    if (
        manifest.segmentation_version != segmentation_version
        or manifest.source_snapshot_digest != question_input.content_digest
        or manifest.digest != _manifest_digest(manifest)
        or manifest.sources
        != tuple(
            _source_identity(
                item.evidence_ref,
                item.source,
                structural_version=saved_source.structural_version,
            )
            for item, saved_source in zip(
                question_input.evidence, manifest.sources, strict=True
            )
        )
    ):
        raise SpanManifestPreparationError(
            "Saved span manifest differs from frozen input"
        )
    sources = {item.evidence_ref: item.source for item in question_input.evidence}
    if len(sources) != len(question_input.evidence):
        raise SpanManifestPreparationError("Duplicate selected evidence references")
    ids = [span.span_id for span in manifest.spans]
    if len(ids) != len(set(ids)) or any(
        span.evidence_ref not in sources
        or span.start_offset < 0
        or span.end_offset > len(sources[span.evidence_ref].content)
        or span.start_offset >= span.end_offset
        or sources[span.evidence_ref].content[span.start_offset : span.end_offset]
        != span.text
        for span in manifest.spans
    ):
        raise SpanManifestPreparationError(
            "Saved span IDs or ranges differ from original chunks"
        )


# Helpers shared by prepare_span_input and verify_span_manifest.


def _source_identity(
    evidence_ref: str, source: SelectedEvidenceSource, *, structural_version: str
) -> SpanSource:
    return SpanSource(
        evidence_ref=evidence_ref,
        chunk_id=source.chunk_id,
        operation_id=str(source.operation_id),
        document_id=source.document_id,
        document_sha256=source.document_sha256,
        chunk_sha256=source.chunk_content_sha256,
        section_path=source.section_path,
        start_offset=source.start_offset,
        end_offset=source.end_offset,
        structural_version=structural_version,
    )


def _manifest_digest(manifest: FrozenSpanManifest) -> str:
    payload = asdict(manifest)
    payload.pop("digest")
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(encoded.encode("utf-8")).hexdigest()
