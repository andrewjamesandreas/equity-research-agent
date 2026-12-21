# Store raw filings and accession manifests

Read when persisting validated SEC responses or recording their stage status.

Store raw SEC bytes in versioned object storage before parsing. RustFS is the current backing store, but ingestion code must depend on an S3-compatible storage interface rather than RustFS-specific behaviour.

Suggested identity:

```text
bucket: research-source-documents

key:
sec-edgar/
cik={cik}/
accession={accession_number}/
raw/
{document_name}
```

Keep primary documents and exhibits distinct beneath the accession. Never overwrite a different document at an existing accession/document identity. If the same URL later returns different bytes, retain both hashes, raise a data-integrity event, and do not silently replace the prior source.

## Source records and processing metadata

Keep filing identity, raw document provenance, and processing state separate.
The immutable SEC Filing Document owns the object key, checksum, byte length,
source URL, acquisition metadata, CIK, accession, and document name. Its presence
proves raw acquisition, not completion of parsing, chunking, or embedding.

Processing jobs save the Selected Filing Set and resolved policy snapshots.
Chunking operations own complete Filing Chunk Sets; per-chunk embedding records
own their policy-specific results. Use these existing records rather than adding
a persisted parsed artifact or assigning a single stage enum to an accession.
See [reconciliation owners](./reconcile-filing-manifest.md#durable-owners) for
completion criteria and [database design](../../../../docs/database-design.md)
for the persisted relationships.

Keep acquisition and selection diagnostics visible. Every selected document must
finish chunking and embedding for its processing job to complete; an exhibit is
not exempt because it was optional during discovery. Excluded documents are not
failed processing work.

Store amendment accessions independently and record their relationship to the amended filing when it is discoverable. An amendment never replaces the original in storage.
