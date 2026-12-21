import asyncio
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest

from app.api.filing_tables import FilingTableReader
from app.services.documents.sec_edgar.chunk_citation_spans import SpanPreparationError
from app.services.research_jobs.question_assessment.inputs import SelectedEvidenceSource
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
)
from app.external_apis.adapters.object_storage import ObjectStorage


async def test_disconnected_reader_finishes_one_download_and_other_sections_use_their_own_layout():
    html = (
        b"<h2>Item 1. Business</h2><p>Revenue | 20</p>"
        b"<h2>Item 2. Properties</h2><table>"
        b"<tr><td>Revenue</td><td>20</td></tr></table>"
    )
    content = "Revenue | 20"
    fields = {
        "document_sha256": sha256(html).hexdigest(),
        "chunking_policy": CURRENT_SEC_PARSER_RELEASE.policy,
        "start_offset": 0,
        "content": content,
        "chunk_content_sha256": sha256(content.encode()).hexdigest(),
    }
    source = Mock(spec=SelectedEvidenceSource, section_path="item_1", **fields)
    table_source = Mock(spec=SelectedEvidenceSource, section_path="item_2", **fields)
    started, release = asyncio.Event(), asyncio.Event()

    async def download(_):
        started.set()
        await release.wait()
        return html

    storage = AsyncMock(spec=ObjectStorage)
    storage.read.side_effect = download
    reader = FilingTableReader()

    first = asyncio.create_task(reader.read(storage, "filing.htm", "10-K", source))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    # The cancelled request's shared download still occupies the only slot.
    duplicate = asyncio.create_task(reader.read(storage, "filing.htm", "10-K", source))
    other = asyncio.create_task(
        reader.read(storage, "filing.htm", "10-K", table_source)
    )
    await asyncio.sleep(0)
    storage.read.assert_awaited_once()
    release.set()

    prose, table = await asyncio.gather(duplicate, other)
    assert prose == b"[]"
    assert b'"text":"Revenue"' in table
    assert await reader.read(storage, "filing.htm", "10-K", table_source) == table
    assert storage.read.await_count == 2


async def test_cached_current_table_cannot_resolve_a_citation_from_a_retired_parser_release():
    html = (
        b"<h2>Part II</h2><h2>Item 1. Legal Proceedings</h2><p>Pending.</p>"
        b"<p>Item 5. Other Information</p><table><tr><td>Votes</td><td>20</td></tr></table>"
    )
    content = "Votes | 20"
    fields = {
        "document_sha256": sha256(html).hexdigest(),
        "section_path": "part_ii_item_5",
        "start_offset": 0,
        "content": content,
        "chunk_content_sha256": sha256(content.encode()).hexdigest(),
    }
    current_policy = CURRENT_SEC_PARSER_RELEASE.policy
    historical = Mock(
        spec=SelectedEvidenceSource,
        chunking_policy=current_policy.model_copy(update={"version": "v26"}),
        **fields,
    )
    corrected = Mock(
        spec=SelectedEvidenceSource, chunking_policy=current_policy, **fields
    )
    storage = AsyncMock(spec=ObjectStorage)
    storage.read.return_value = html
    reader = FilingTableReader()

    table = await reader.read(storage, "filing.htm", "10-Q", corrected)

    assert b'"text":"Votes"' in table
    with pytest.raises(SpanPreparationError, match="cannot be parsed"):
        await reader.read(storage, "filing.htm", "10-Q", historical)
