# Parse SEC filing documents into sections

Read when changing the HTML parsing used by Document Chunking.

The chunking service reads and verifies the raw SEC Filing Document, parses it
into an in-memory `ParsedDocument`, then builds the Filing Chunk Set. Parsing
preserves filing semantics before token splitting; it does not publish a separate
durable parsed artifact. For the source and policy boundary, follow the
[workflow's architecture pointers](../ingestion-flow.md#design-target).

## Preserve structure

For 10-Ks, identify available item boundaries such as Business, Risk Factors, MD&A, Market Risk, Financial Statements, and Controls and Procedures. For 10-Qs, preserve Part I / Part II item boundaries. For 8-Ks, preserve its item numbers. Exact sections vary by filing; do not invent absent items.

Remove or normalize presentation noise:

```text
stylesheets
scripts
navigation artifacts
page numbers
repeated headers
decorative whitespace
non-semantic formatting
```

Retain headings, paragraphs, lists, tables, footnotes, visible inline-XBRL text, and all section boundaries. Do not discard tables: retain structured table objects and an LLM-readable textual rendering.

Illustrative in-memory structure (not a persisted schema or serialization API):

```json
{
  "accession_number": "0000320193-25-000079",
  "form": "10-Q",
  "sections": [
    {
      "section_id": "part_1_item_2",
      "title": "Management's Discussion and Analysis",
      "text": "...",
      "tables": []
    }
  ]
}
```

Keep documents from different accessions separate. Carry source identity and the
raw checksum through the chunking context and retain the resolved policy on the
chunking operation. Preserve section-text offsets so chunks can locate their
source content. A change to parsing behavior needs a new chunking-policy version
and rebuilds from stored raw bytes, without another SEC download.
