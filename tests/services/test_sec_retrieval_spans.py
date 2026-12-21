"""Golden SEC source span review and verification."""

from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
)
from evaluation.sec_retrieval.loaders import load_golden_set
from evaluation.sec_retrieval.resolver import ResolvedPinnedDocument
from evaluation.sec_retrieval.spans import (
    PinnedSource,
    SpanValidationError,
    annotate_span,
    parsed_sections,
    read_pinned_sources,
    validate_golden_spans,
)


HTML = b"<h2>Item 7. Management Discussion</h2><p>Revenue rose 12 percent.</p>"
QUARTER = b"<h2>Part II</h2><h3>Item 1. Legal Proceedings</h3><p>No proceedings.</p>"


def fixture(tmp_path: Path, *, html: bytes = HTML, form_type: str = "10-K"):
    digest = sha256(html).hexdigest()
    document = EvaluationDocumentSet.model_validate(
        {
            "document_set_id": "pinned",
            "version": "v1",
            "documents": [
                {
                    "cik": "0000320193",
                    "accession_number": "0000320193-25-000001",
                    "document_name": "report.htm",
                    "document_sha256": digest,
                }
            ],
        }
    )
    source = PinnedSource(digest, form_type, html)
    path, text = next(iter(parsed_sections(source).items()))
    selected = text[:7]
    span = {
        "document_sha256": digest,
        "section_path": path,
        "start_offset": 0,
        "end_offset": 7,
        "text_sha256": sha256(selected.encode()).hexdigest(),
        "note": "reviewed",
    }
    golden = {
        "evaluation_set_id": "gold",
        "version": "v1",
        "question_set_id": "sec-core",
        "question_set_version": "v1",
        "document_set_id": "pinned",
        "questions": [
            {
                "question_id": "q1",
                "evidence_requirements": [
                    {
                        "requirement_id": "r1",
                        "evidence_role": "required",
                        "acceptable_spans": [span],
                    }
                ],
            }
        ],
    }
    golden_path = tmp_path / "golden.yaml"
    document_path = tmp_path / "documents.yaml"
    source_path = tmp_path / "report.htm"
    golden_path.write_text(yaml.safe_dump(golden), encoding="utf-8")
    document_path.write_text(yaml.safe_dump(document.model_dump()), encoding="utf-8")
    source_path.write_bytes(html)
    return golden, golden_path, document_path, source_path, document, source, span


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("html", "form_type", "expected"),
    [
        (HTML, "10-K", "item_7"),
        (QUARTER, "10-Q", "part_ii_item_1"),
    ],
)
async def test_span_validation_accepts_production_paths_and_multiple_spans(
    tmp_path: Path, html: bytes, form_type: str, expected: str
) -> None:
    golden, path, _, _, document, source, span = fixture(
        tmp_path, html=html, form_type=form_type
    )
    assert span["section_path"] == expected
    golden["questions"][0]["evidence_requirements"][0]["acceptable_spans"].append(
        {
            **span,
            "start_offset": 1,
            "end_offset": 5,
            "text_sha256": sha256(
                parsed_sections(source)[expected][1:5].encode()
            ).hexdigest(),
        }
    )
    path.write_text(yaml.safe_dump(golden), encoding="utf-8")
    golden_set = load_golden_set(path)
    resolved = ResolvedPinnedDocument(
        document_id=1,
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="report.htm",
        form_type=form_type,
        document_sha256=source.document_sha256,
        object_key="sec/report.htm",
        object_uri="s3://sec/report.htm",
    )

    async def read_source(object_key: str) -> bytes:
        assert object_key == resolved.object_key
        return html

    sources = await read_pinned_sources((resolved,), read_source)
    validate_golden_spans(golden_set, document, sources)

    assert len(golden_set.questions[0].evidence_requirements[0].acceptable_spans) == 2


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda span: span.update(section_path="item_8"), "missing section"),
        (lambda span: span.update(end_offset=10000), "exceeds section"),
        (lambda span: span.update(text_sha256="0" * 64), "text hash mismatch"),
    ],
)
def test_span_validation_rejects_invalid_spans(
    tmp_path: Path, change, message: str
) -> None:
    golden, path, _, _, document, source, span = fixture(tmp_path)
    change(span)
    path.write_text(yaml.safe_dump(golden), encoding="utf-8")
    with pytest.raises(SpanValidationError, match=message) as error:
        validate_golden_spans(
            load_golden_set(path), document, {source.document_sha256: source}
        )
    assert "question q1, requirement r1" in str(error.value)
    assert f"document {source.document_sha256}, section {span['section_path']}" in str(
        error.value
    )


def test_span_validation_rejects_changed_source_bytes(tmp_path: Path) -> None:
    _, path, _, _, document, source, _ = fixture(tmp_path)
    changed = PinnedSource(source.document_sha256, source.form_type, HTML + b"changed")
    with pytest.raises(SpanValidationError, match="pinned SHA-256"):
        validate_golden_spans(
            load_golden_set(path), document, {source.document_sha256: changed}
        )


def test_span_validation_rejects_changed_normalized_sections(tmp_path: Path) -> None:
    _, path, _, _, document, source, _ = fixture(tmp_path)
    changed = PinnedSource(source.document_sha256, "10-Q", source.raw_bytes)
    with pytest.raises(SpanValidationError, match="missing section"):
        validate_golden_spans(
            load_golden_set(path), document, {source.document_sha256: changed}
        )


def test_span_validation_requires_each_pinned_source(tmp_path: Path) -> None:
    _, path, _, _, document, _, _ = fixture(tmp_path)

    with pytest.raises(SpanValidationError, match="source document unavailable"):
        validate_golden_spans(load_golden_set(path), document, {})


def test_cli_can_annotate_first_span_on_draft_requirement(tmp_path: Path) -> None:
    golden, golden_path, document_path, source_path, _, source, _ = fixture(tmp_path)
    golden["questions"][0]["evidence_requirements"][0]["acceptable_spans"] = []
    golden_path.write_text(yaml.safe_dump(golden), encoding="utf-8")
    args = [
        "--golden-set",
        str(golden_path),
        "--document-set",
        str(document_path),
        "--question-id",
        "q1",
        "--requirement-id",
        "r1",
        "--document-sha256",
        source.document_sha256,
        "--source-file",
        str(source_path),
        "--form-type",
        "10-K",
        "--section-path",
        "item_7",
        "--start-offset",
        "0",
        "--end-offset",
        "7",
        "--note",
        "reviewed",
    ]
    result = CliRunner().invoke(annotate_span, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert "text_sha256:" in result.output


def test_cli_displays_and_confirms_span_fragment(tmp_path: Path) -> None:
    _, golden_path, document_path, source_path, _, source, span = fixture(tmp_path)
    args = [
        "--golden-set",
        str(golden_path),
        "--document-set",
        str(document_path),
        "--question-id",
        "q1",
        "--requirement-id",
        "r1",
        "--document-sha256",
        source.document_sha256,
        "--source-file",
        str(source_path),
        "--form-type",
        "10-K",
        "--section-path",
        "item_7",
        "--start-offset",
        "0",
        "--end-offset",
        "7",
        "--note",
        "reviewed",
    ]
    result = CliRunner().invoke(annotate_span, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert "[item_7]" in result.output
    assert "Selected [0:7]" in result.output
    assert span["text_sha256"] in result.output
    assert "note: reviewed" in result.output
    declined = CliRunner().invoke(annotate_span, args, input="n\n")
    assert declined.exit_code != 0
    assert "text_sha256:" not in declined.output
