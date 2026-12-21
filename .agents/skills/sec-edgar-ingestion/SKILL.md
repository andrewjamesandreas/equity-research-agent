---
name: sec-edgar-ingestion
description: Design and implement durable, traceable SEC EDGAR filing ingestion for investment research.
---

# SEC EDGAR research ingestion

Use SEC EDGAR as the authoritative source for US public-company regulatory
filings. This skill discovers, retrieves, validates, and stores a citeable
filing corpus for investment research. It does not produce an investment Thesis
or normalize financial statements.

The ingestion implementation must be deterministic, idempotent,
provenance-preserving, reproducible, and incremental.

## Canonical identities

A ticker is a user-facing lookup value, not a permanent SEC identity. Resolve
it to a CIK and retain both forms where required:

```text
integer CIK: 320193
SEC API CIK: 0000320193
```

Use `CIK + accession_number` as the immutable filing identity. Never identify
a filing by its date, form, filename, or title alone. Every derived artifact
must retain its accession number.

## Source preservation

Persist the exact raw SEC document bytes as an immutable SEC Filing Document
before parsing. Parsing runs within Document Chunking; its in-memory structure
is not a separate durable prerequisite. Store selected exhibits as separate
documents under their parent accession.

## Workflow

Read [SEC EDGAR research-pull workflow](./ingestion-flow.md) before
implementation work. It routes parsing, chunking, and representation-reuse
changes to the owning package guides, and other tasks to focused
references. Load only the branch needed for the task.
