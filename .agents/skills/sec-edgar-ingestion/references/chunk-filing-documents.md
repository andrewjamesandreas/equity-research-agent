# Chunk verified SEC Filing Documents

Read when changing Filing Chunk Set production for retrieval or embeddings.

Document Chunking consumes verified raw bytes and a resolved Chunking Policy.
It parses the document in memory and publishes the complete Filing Chunk Set
atomically through one Regulatory Filing Chunking Operation. Follow the
[workflow's architecture pointers](../ingestion-flow.md#design-target) for this
boundary and [ingestion lifecycle](./ingestion-lifecycle.md#version-dimensions)
for policy changes and reuse.

Use the hierarchy:

```text
filing -> part -> item -> subsection -> paragraph/table -> chunk
```

Never merge major SEC items merely to satisfy a target token size: for example, Risk Factors and MD&A must remain separate. Within a large section, split on subheadings, paragraph boundaries, and table boundaries before applying token limits. Use overlap only at the lowest practical level and never across unrelated subsections.

Every chunk must resolve to its operation, source Document, section, and source
offsets. This illustrative provenance projection may join those records; it is
not a prescription to duplicate filing metadata on each chunk:

```json
{
  "chunk_id": "...",
  "source": "sec_edgar",
  "ticker": "AAPL",
  "cik": "0000320193",
  "accession_number": "0000320193-25-000079",
  "form": "10-Q",
  "filing_date": "2025-08-01",
  "report_date": "2025-06-28",
  "section_id": "part_1_item_2",
  "section_title": "Management's Discussion and Analysis",
  "source_document": "aapl-20250628.htm",
  "source_url": "...",
  "raw_document_sha256": "...",
  "chunking_operation_id": "...",
  "chunking_policy": {"policy_id": "...", "version": "..."},
  "source_start_offset": 0,
  "source_end_offset": 100
}
```

Retain the deterministic chunk key alongside the application-owned chunk identity.
The current key binds document identity/checksum, section, policy settings,
chunk index, and content. Reuse the completed operation for the same document and
compatible policy; a changed parsing or chunking policy rebuilds from raw bytes,
including parsing. Partial chunk collections are not valid Filing Chunk Sets.
