"""Acquire selected SEC passages' spans from saved chunk structure or filings.

Saved citation spans are used when every selected chunk has them. Otherwise the
verified filings are reread from object storage and reparsed, one reparse at a
time per worker process.
"""

import asyncio
from collections.abc import Callable, Collection, Coroutine, Mapping
from typing import Any, NamedTuple, Protocol

from botocore.exceptions import ClientError
from pydantic import JsonValue

from app.external_apis.adapters import object_storage
from app.services.documents.sec_edgar import chunk_citation_spans
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
    SpanManifestPreparationError,
    prepare_span_input,
)
from app.services.documents.regulatory_filings import policies


class FilingIdentity(NamedTuple):
    """Saved filing HTML location and the identity its chunks were built from."""

    object_key: str
    content_sha256: str
    form_type: str


class FilingSourceStore(Protocol):
    """Read the saved chunk structure and filing identities behind selected evidence."""

    async def load_saved_citation_spans(
        self, chunk_ids: Collection[str]
    ) -> Mapping[str, JsonValue]:
        """Return each chunk's saved citation spans JSON, or None, by chunk ID."""
        ...

    async def load_filing_identities(
        self, document_ids: Collection[int]
    ) -> Mapping[int, FilingIdentity]:
        """Return the saved filing identities found for the given document IDs."""
        ...


async def prepare_question_span_input(
    question_input: QuestionAssessmentInput,
    store: FilingSourceStore,
    storage: object_storage.ObjectStorage,
) -> PreparedCitationInput:
    """Use saved chunk structure, else wait to reparse filings one at a time.

    Raises:
        SpanPreparationError: Filing records, HTML, or citable structure is
            missing or differs from the selected evidence.
    """
    chunk_ids = {item.source.chunk_id for item in question_input.evidence}
    saved = await store.load_saved_citation_spans(chunk_ids)
    prepared = await asyncio.to_thread(
        prepare_saved_question_input, question_input, saved
    )
    if prepared is not None:
        return prepared
    return await _worker_filing_reparse.wait_then_run(
        lambda: _reparse_filings(question_input, store, storage)
    )


def prepare_saved_question_input(
    question_input: QuestionAssessmentInput,
    saved_spans: Mapping[str, JsonValue],
) -> PreparedCitationInput | None:
    """Prepare spans from the citation spans saved with each selected chunk.

    Args:
        question_input: Frozen selected evidence for one question.
        saved_spans: Saved citation spans JSON, or None, keyed by chunk ID.

    Returns:
        The prepared input, or None when any selected chunk lacks saved
        citation spans of a supported version and its filing must be reparsed.
    """
    citation_spans = {}
    for evidence in question_input.evidence:
        chunk_spans = chunk_citation_spans.saved_citation_spans(
            saved_spans.get(evidence.source.chunk_id)
        )
        if chunk_spans is None:
            return None
        citation_spans[evidence.evidence_ref] = chunk_spans
    return prepare_span_input(question_input, citation_spans)


def project_question_input(
    question_input: QuestionAssessmentInput,
    html_by_document: Mapping[int, bytes],
    identities: Mapping[int, FilingIdentity],
) -> PreparedCitationInput:
    """Reuse each filing parse within this question while verifying every passage."""
    filings: dict[
        tuple[int, policies.ChunkingPolicy], chunk_citation_spans.VerifiedFiling
    ] = {}
    citation_spans = {}
    for evidence in question_input.evidence:
        source = evidence.source
        _, checksum, form_type = identities[source.document_id]
        if checksum != source.document_sha256:
            raise SpanManifestPreparationError("Saved filing document checksum differs")
        key = (source.document_id, source.chunking_policy)
        if key not in filings:
            filings[key] = chunk_citation_spans.parse_verified_filing(
                saved_html=html_by_document[source.document_id],
                chunking_policy=source.chunking_policy,
                document_sha256=checksum,
                form_type=form_type,
            )
        citation_spans[evidence.evidence_ref] = (
            chunk_citation_spans.project_verified_chunk(
                filings[key],
                section_path=source.section_path,
                chunk_start=source.start_offset,
                chunk_content=source.content,
                chunk_sha256=source.chunk_content_sha256,
            )
        )
    return prepare_span_input(question_input, citation_spans)


async def _reparse_filings(
    question_input: QuestionAssessmentInput,
    store: FilingSourceStore,
    storage: object_storage.ObjectStorage,
) -> PreparedCitationInput:
    """Read verified filings asynchronously, then project them on a thread.

    Raises:
        SpanManifestPreparationError: A filing record or its HTML is missing.
    """
    document_ids = {item.source.document_id for item in question_input.evidence}
    identities = await store.load_filing_identities(document_ids)
    if set(identities) != document_ids:
        raise SpanManifestPreparationError("Selected filing document is unavailable")
    try:
        html_by_document = {
            document_id: await storage.read(identity.object_key)
            for document_id, identity in identities.items()
        }
    except (ClientError, FileNotFoundError, KeyError) as exc:
        raise SpanManifestPreparationError("Saved filing HTML is unavailable") from exc
    return await asyncio.to_thread(
        project_question_input, question_input, html_by_document, identities
    )


class _ExclusiveFilingReparse:
    """Admit one filing reparse at a time within a worker process.

    Only a reparse fetches and retains filing bytes. A cancelled caller's reparse
    keeps the slot until its thread finishes, so the next one waits for it.
    """

    def __init__(self) -> None:
        self._active: asyncio.Task[PreparedCitationInput] | None = None

    async def wait_then_run(
        self, reparse: Callable[[], Coroutine[Any, Any, PreparedCitationInput]]
    ) -> PreparedCitationInput:
        """Wait for any running reparse to finish, then run ``reparse`` alone."""
        while self._active is not None:
            await asyncio.wait((self._active,))
        task = asyncio.create_task(reparse())
        self._active = task
        task.add_done_callback(self._release)
        return await asyncio.shield(task)

    def _release(self, task: asyncio.Task[PreparedCitationInput]) -> None:
        self._active = None
        if not task.cancelled():
            task.exception()  # Observe failures even after the caller has cancelled.


# A Taskiq worker runs one event loop. All research jobs in that worker share
# this slot, including while an abandoned caller's projection finishes.
_worker_filing_reparse = _ExclusiveFilingReparse()
