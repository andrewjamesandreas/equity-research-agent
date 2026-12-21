# Reconcile the filing manifest

Read when deciding whether selected documents need acquisition, chunking, or
embedding work.

Use the unique identity:

```text
CIK + accession_number
```

Do not use a filing date, report date, form, filename, or object-store key as the identity or completion signal.

## Durable owners

An accession may contain multiple documents. Include the document name when
looking up raw evidence, then use the resolved policies to identify processing
work. The current path uses these owners, rather than one accession-wide stage enum:

| Owner | Completion evidence |
| --- | --- |
| SEC Filing Document | Immutable raw object with source metadata, checksum, and length. |
| Regulatory Filing Chunking Operation | `completed` operation with one complete Filing Chunk Set for the document/policy. |
| Filing Chunk Embedding | `completed` per-chunk result under the selected Embedding Policy. |
| SEC Filing Processing Job | `completed` only after all selected documents finish chunking and embedding. |

Job, chunking-operation, and embedding lifecycles each use `pending`, `running`,
`completed`, and `failed`; raw Document existence is not their completion signal.
The [database guide](../../../../docs/database-design.md) and
[document services ownership map](../../../../src/app/services/documents/README.md)
locate the records and their repositories. Keep discovery diagnostics visible;
once an exhibit is selected, its processing failure blocks the job just like a
selected primary-document failure.

## Reconciliation rules

1. Discover the required filings from current submissions metadata.
2. Look up each selected document by `CIK + accession_number + document_name`.
3. Skip raw retrieval only when the stored raw source has passed integrity checks and its document record contains the expected source URL and checksum.
4. Reuse a compatible completed chunking operation. Otherwise read verified raw
   bytes and parse within chunking; there is no separate durable parsed stage.
   Resume embedding from completed chunks, reusing compatible completed embeddings.
5. Surface a previous failure. Retry it only under its recorded retry policy; never silently omit the accession or document.

An unchanged incremental run should make no SEC document downloads.

## Concurrent workers

Use the existing operation and per-chunk embedding claims described in
the [database ownership rules](../../../../docs/database-design.md#key-ownership-and-integrity-rules).
These atomic transitions issue expiring tokens; they do not require a new generic
manifest lease. Raw reads, parsing, and embedding execution run without an open
database transaction.

- A worker that owns a live lease may perform the stage and then atomically
  persist its result under the current claim token.
- A competing worker must not perform duplicate work. It reads the completed
  result or waits/retries after the lease expires.
- An expired lease may be claimed by another worker only after checking whether
  the prior worker persisted a completed artifact.

Object storage alone is not a concurrency mechanism. The owning repositories
coordinate work and fence stale completion/failure writes with claim tokens.
