"""Review and validate source spans against pinned SEC filing bytes."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import click
import yaml
from pydantic import ValidationError

from app.services.documents.sec_edgar.filing_parsers import SecFilingHtmlParser
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
    GoldenEvidenceSpan,
    GoldenRetrievalSet,
)
from evaluation.sec_retrieval.loaders import (
    load_document_set,
    load_golden_set,
)
from evaluation.sec_retrieval.resolver import ResolvedPinnedDocument


class SpanValidationError(ValueError):
    """A label does not identify the claimed immutable source text."""


@dataclass(frozen=True)
class PinnedSource:
    """Local immutable source bytes and the stored filing form."""

    document_sha256: str
    form_type: str
    raw_bytes: bytes


async def read_pinned_sources(
    documents: Iterable[ResolvedPinnedDocument],
    read_source: Callable[[str], Awaitable[bytes]],
) -> dict[str, PinnedSource]:
    """Read each resolved document's stored bytes, keyed by its pinned SHA-256."""
    return {
        document.document_sha256: PinnedSource(
            document.document_sha256,
            document.form_type,
            await read_source(document.object_key),
        )
        for document in documents
    }


def parsed_sections(source: PinnedSource) -> dict[str, str]:
    """Verify source bytes and return production-normalized section text.

    Args:
        source: Filing bytes, form type, and pinned checksum.

    Returns:
        Section text keyed by its structural path.

    Raises:
        SpanValidationError: If the bytes or structural paths are inconsistent.
    """
    if sha256(source.raw_bytes).hexdigest() != source.document_sha256:
        raise SpanValidationError("SEC document bytes do not match pinned SHA-256")
    document = SecFilingHtmlParser().parse(
        source.raw_bytes.decode("utf-8"), form_type=source.form_type
    )
    sections: dict[str, str] = {}
    for section in document.sections:
        if section.path in sections:
            raise SpanValidationError(f"duplicate section path: {section.path}")
        sections[section.path] = section.text
    return sections


def _validate_span(
    span: GoldenEvidenceSpan,
    allowed: set[str],
    sources: Mapping[str, PinnedSource],
    section_cache: dict[str, dict[str, str]],
) -> None:
    """Check one label against a pinned, normalized source section."""
    digest = span.document_sha256
    if digest not in allowed or digest not in sources:
        raise SpanValidationError("source document unavailable")
    if digest not in section_cache:
        if sources[digest].document_sha256 != digest:
            raise SpanValidationError("source document identity mismatch")
        section_cache[digest] = parsed_sections(sources[digest])
    section = section_cache[digest].get(span.section_path)
    if section is None:
        raise SpanValidationError("missing section")
    if span.end_offset > len(section):
        raise SpanValidationError("span exceeds section")
    selected = section[span.start_offset : span.end_offset]
    if sha256(selected.encode("utf-8")).hexdigest() != span.text_sha256:
        raise SpanValidationError("selected text hash mismatch")


def validate_golden_spans(
    golden: GoldenRetrievalSet,
    documents: EvaluationDocumentSet,
    sources: Mapping[str, PinnedSource],
) -> None:
    """Validate every acceptable span against freshly parsed pinned bytes.

    Args:
        golden: Labels and evidence requirements to verify.
        documents: Manifest defining the allowed source hashes.
        sources: Immutable source bytes and form types keyed by document hash.

    Raises:
        SpanValidationError: If a requirement has no spans or any label does
            not identify the claimed text in a pinned filing.
    """
    allowed = {document.document_sha256 for document in documents.documents}
    section_cache: dict[str, dict[str, str]] = {}
    for question in golden.questions:
        for requirement in question.evidence_requirements:
            if not requirement.acceptable_spans:
                raise SpanValidationError(
                    f"question {question.question_id}, requirement "
                    f"{requirement.requirement_id}: no acceptable spans"
                )
            for span in requirement.acceptable_spans:
                label = (
                    f"question {question.question_id}, requirement "
                    f"{requirement.requirement_id}, document {span.document_sha256}, "
                    f"section {span.section_path}"
                )
                try:
                    _validate_span(span, allowed, sources, section_cache)
                except SpanValidationError as exc:
                    raise SpanValidationError(f"{label}: {exc}") from exc


@click.command()
@click.option(
    "--golden-set", type=click.Path(path_type=Path, exists=True), required=True
)
@click.option(
    "--document-set", type=click.Path(path_type=Path, exists=True), required=True
)
@click.option("--question-id", required=True)
@click.option("--requirement-id", required=True)
@click.option("--document-sha256", required=True)
@click.option(
    "--source-file", type=click.Path(path_type=Path, exists=True), required=True
)
@click.option("--form-type", required=True)
@click.option("--section-path", required=True)
@click.option("--start-offset", type=int, required=True)
@click.option("--end-offset", type=int, required=True)
@click.option("--note", required=True)
def annotate_span(
    golden_set: Path,
    document_set: Path,
    question_id: str,
    requirement_id: str,
    document_sha256: str,
    source_file: Path,
    form_type: str,
    section_path: str,
    start_offset: int,
    end_offset: int,
    note: str,
) -> None:
    """Inspect a pinned filing and emit a confirmed YAML span fragment.

    Args:
        golden_set: Draft golden-set YAML file.
        document_set: Pinned document manifest YAML file.
        question_id: Existing question to label.
        requirement_id: Existing evidence requirement to label.
        document_sha256: Expected SHA-256 of the selected filing.
        source_file: Local file containing the pinned source bytes.
        form_type: SEC form type used by the production parser.
        section_path: Structural path of the selected section.
        start_offset: Inclusive character offset within the section.
        end_offset: Exclusive character offset within the section.
        note: Reviewer note included in the emitted fragment.

    Raises:
        click.ClickException: If the selection is invalid or not confirmed.
    """
    try:
        golden = load_golden_set(golden_set)
        documents = load_document_set(document_set)
        raw_bytes = source_file.read_bytes()
    except (OSError, ValidationError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if golden.document_set_id != documents.document_set_id:
        raise click.ClickException("golden set references a different document set")
    if not any(d.document_sha256 == document_sha256 for d in documents.documents):
        raise click.ClickException("document hash is absent from pinned document set")
    if not any(
        q.question_id == question_id
        and any(r.requirement_id == requirement_id for r in q.evidence_requirements)
        for q in golden.questions
    ):
        raise click.ClickException("draft evidence requirement not found")
    try:
        sections = parsed_sections(PinnedSource(document_sha256, form_type, raw_bytes))
    except (SpanValidationError, UnicodeDecodeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    for path, content in sections.items():
        click.echo(f"\n[{path}]\n{content}")
    section = sections.get(section_path)
    if section is None:
        raise click.ClickException(f"missing section: {section_path}")
    if start_offset < 0 or end_offset <= start_offset or end_offset > len(section):
        raise click.ClickException("invalid half-open section offsets")
    selected = section[start_offset:end_offset]
    click.echo(
        f"\nSelected [{start_offset}:{end_offset}] from {section_path}:\n{selected}"
    )
    if not click.confirm("Confirm this source span?", default=False):
        raise click.ClickException("span not confirmed")
    span = GoldenEvidenceSpan(
        document_sha256=document_sha256,
        section_path=section_path,
        start_offset=start_offset,
        end_offset=end_offset,
        text_sha256=sha256(selected.encode("utf-8")).hexdigest(),
        note=note,
    )
    click.echo(yaml.safe_dump(span.model_dump(), sort_keys=False).rstrip())


if __name__ == "__main__":
    annotate_span()
