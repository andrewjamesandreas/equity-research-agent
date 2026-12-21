# SEC EDGAR ingestion lifecycle

Read for end-to-end ingestion, retries, historical initialization, incremental updates, point-in-time research, or completion checks.

## Version dimensions

Keep source identity and representation-policy identities distinct:

| Artifact | Identity |
| --- | --- |
| Source | accession number and raw SHA-256 |
| Filing Chunk Set, including HTML parsing | resolved Chunking Policy ID/version and settings |
| Filing Chunk Embedding | resolved Embedding Policy ID/version, model, and settings |

Reuse a completed chunking operation for the same immutable source and compatible
policy. A parsing or chunking change requires a new policy version and rebuilds
the Filing Chunk Set by reading, verifying, and parsing stored raw bytes.
It does not redownload the source or reuse a persisted parsed projection.
An embedding-only change reuses compatible chunks and produces embeddings under
the new policy. Existing policy definitions and completed representations retain
their original meaning; see the [representation policy guide](../../../../src/app/services/documents/regulatory_filings/README.md).

## Time semantics and amendments

Always retain both `report_date` and `filing_date`. The former describes the economic period; the latter (preferably the SEC acceptance timestamp) defines when the information became public. For `as_of` research, filter before agent access: include only filings public by that timestamp. This prevents look-ahead bias.

Forms ending in `/A` are amendments. Store them as their own accessions and allow downstream research to decide what they supersede; do not assume they republish the entire original filing.

## Initialization and updates

For the first pull, use the caller-supplied filing-selection policy to establish
the initial scope. Do not broaden the scope or backfill history without a new
policy version.

For later pulls, compare submissions metadata with durable accession state and process only new or incomplete accessions.

## Failure and completion behaviour

Persist diagnostics for failures, including error type, stage/version, time, and retryability. Never silently drop a selected filing. The orchestrator must distinguish "no filing selected by policy" from "selected filing ingestion failed."

The [processing service](../../../../src/app/services/documents/sec_edgar/processing.py)
records each job's vector-free outcome, counts, and failure detail on its
`SecFilingProcessingJob` row; read the job for them. Durable raw acquisition
does not establish retrieval readiness. A processing job completes only after
every document in its Selected Filing Set has a complete Filing Chunk Set and
the policy-required embeddings. A selected-document failure prevents completion;
documents excluded by policy are not failed processing work. An empty selection
may complete successfully. See the [glossary](../../../../GLOSSARY.md)
for these boundaries.

## Integrity rules

Never guess a CIK, accession number, or filename; silently replace source documents; silently drop failures; mix sections across filings; treat a ticker as a permanent identity; equate filing and reporting dates; treat amendments as replacements; or discard raw source and provenance after parsing.

Document ingestion is separate from normalized SEC XBRL financial-statement ingestion. They can share CIK, accession number, and filing metadata, but they must not be coupled by parsing filing HTML into financial facts.
