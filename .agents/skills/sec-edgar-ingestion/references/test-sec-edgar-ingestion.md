# Test SEC EDGAR ingestion

Read when implementing or changing any EDGAR ingestion stage.

Use stored SEC response fixtures; tests must not make live SEC requests. Cover
these behaviours:

| Scenario | Expected result |
| --- | --- |
| Repeat execution of the same processing job | Reuses raw documents, compatible completed chunking operations, and completed embeddings without duplicates or another document download. |
| Selected primary-document failure | Processing job is incomplete and the failure is surfaced. |
| Selected exhibit failure | Failure is retained and blocks processing-job completion; policy-excluded exhibits are not failed work. |
| Selected exhibit | Archive index discovers and records a policy-selected exhibit separately from the primary document. |
| Amendment | Original and `/A` filings remain distinct accessions. |
| Parsing or chunking upgrade | Uses a new Chunking Policy version and reads/parses stored raw bytes without an SEC download or a persisted parsed prerequisite. |
| Embedding-only upgrade | Reuses compatible completed chunks under a new Embedding Policy; completed per-chunk results are independently reusable. |
| Parsing/chunking failure | Does not publish a partial Filing Chunk Set as completed. |
| Historical `as_of` request | Reads required history metadata and excludes filings accepted after `as_of`. |
| Concurrent claim | Only one worker owns a chunking operation or per-chunk embedding claim; stale tokens cannot commit after takeover. |

Assert source provenance at acquisition and in downstream lineage: CIK, accession
number, document identity, source URL, and raw SHA-256. For completed chunks,
also verify source offsets and the resolved Chunking Policy; for embeddings,
verify chunk identity and the resolved Embedding Policy. Follow the
[workflow's architecture pointers](../ingestion-flow.md#design-target) when
changing lifecycle/reuse expectations.
