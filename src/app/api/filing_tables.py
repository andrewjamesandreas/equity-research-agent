"""Bound and reuse SEC table projections after the endpoint authorises a citation."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.documents.sec_edgar.chunk_citation_spans import SpanPreparationError
from app.services.documents.sec_edgar.filing_display import (
    FilingTableDisplay,
    project_filing_tables,
)
from app.services.research_jobs.question_assessment.contracts import CitedPassage
from app.services.research_jobs.question_assessment.inputs import SelectedEvidenceSource
from app.services.documents.regulatory_filings.policies import ChunkingPolicy
from app.external_apis.adapters.object_storage import ObjectStorage
from database.documents.models import SecFilingDocument

NO_FILING_TABLES = b"[]"
"""Serialised empty table list: the reader displays the saved citation text."""


@dataclass(frozen=True)
class _ProjectionKey:
    """Identify a verified immutable chunk and its exact position in a filing."""

    chunking_policy: ChunkingPolicy
    document_sha256: str
    form_type: str
    section_path: str
    chunk_start: int
    chunk_sha256: str


_TABLES = TypeAdapter(tuple[FilingTableDisplay, ...])
_MAX_ENTRIES = 64
_MAX_BYTES = 4 * 1024 * 1024


class FilingTableReader:
    """Keep verified table JSON in one API worker, admitting one cold read at a time."""

    def __init__(self) -> None:
        """Start with no cached layouts or filing reads in flight."""
        self._cache: OrderedDict[_ProjectionKey, bytes] = OrderedDict()
        self._cache_bytes = 0
        self._active: tuple[_ProjectionKey, asyncio.Task[bytes]] | None = None

    async def read_citation(
        self, session: AsyncSession, passage: CitedPassage, storage: ObjectStorage
    ) -> bytes:
        """Read the tables in an authorised citation's saved filing as JSON.

        Closes ``session``, the request's database session, before reading
        storage, so a slow download holds no database connection. Returns
        ``NO_FILING_TABLES`` when the saved filing is missing, has changed, or
        its layout cannot be verified.
        """
        source = passage.source
        document = await session.get(SecFilingDocument, source.document_id)
        if document is None or document.content_sha256 != source.document_sha256:
            return NO_FILING_TABLES
        object_key, form_type = document.object_key, document.form_type
        await session.close()
        try:
            return await self.read(storage, object_key, form_type, source)
        except (BotoCoreError, ClientError, OSError, SpanPreparationError):
            return NO_FILING_TABLES

    async def read(
        self,
        storage: ObjectStorage,
        object_key: str,
        form_type: str,
        source: SelectedEvidenceSource,
    ) -> bytes:
        """Read and project a verified chunk, sharing simultaneous requests for it.

        Callers must authorise the citation first. Cancellation of an HTTP request
        leaves the active task in charge of its slot until the parser thread exits.
        """
        key = _ProjectionKey(
            source.chunking_policy,
            source.document_sha256,
            form_type,
            source.section_path,
            source.start_offset,
            source.chunk_content_sha256,
        )
        while True:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            if self._active is None:
                task = asyncio.create_task(self._load(storage, object_key, key, source))
                self._active = key, task
                task.add_done_callback(self._finished)
            active_key, task = self._active
            if key == active_key:
                return await asyncio.shield(task)
            # A different chunk's failure or cancellation belongs to its own callers.
            await asyncio.wait((task,))

    def _finished(self, task: asyncio.Task[bytes]) -> None:
        """Release the slot and observe errors even if every reader disconnected."""
        self._active = None
        if not task.cancelled():
            task.exception()

    async def _load(
        self,
        storage: ObjectStorage,
        object_key: str,
        key: _ProjectionKey,
        source: SelectedEvidenceSource,
    ) -> bytes:
        """Download after admission and cache only successful projections."""
        saved_html = await storage.read(object_key)

        def render() -> bytes:
            """Verify and serialise the layout off the event loop."""
            tables = project_filing_tables(
                saved_html=saved_html,
                chunking_policy=key.chunking_policy,
                document_sha256=key.document_sha256,
                form_type=key.form_type,
                section_path=key.section_path,
                chunk_start=key.chunk_start,
                chunk_content=source.content,
                chunk_sha256=key.chunk_sha256,
            )
            return _TABLES.dump_json(tables)

        payload = await asyncio.to_thread(render)
        if len(payload) <= _MAX_BYTES:
            while (
                len(self._cache) >= _MAX_ENTRIES
                or self._cache_bytes + len(payload) > _MAX_BYTES
            ):
                _, oldest = self._cache.popitem(last=False)
                self._cache_bytes -= len(oldest)
            self._cache[key] = payload
            self._cache_bytes += len(payload)
        return payload
