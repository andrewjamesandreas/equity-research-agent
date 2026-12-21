# Data-engineering pipelines

The data pipeline prepares financial data and SEC filing evidence for a
ResearchJob. It separates provider acquisition from interpretation and publishes
saved evidence sets for memo writing. Each result retains its source lineage.

## Overview

New API submissions use `financial_memo/v2`. The worker runs financial and SEC
preparation concurrently in independent database sessions. It selects evidence
for the memo once SEC has published its assessments and the financial outcome
is durable.

```mermaid
flowchart LR
    RJ[Financial memo ResearchJob] --> Finance[Required statements and quote; optional peers and TTM]
    Finance --> Selected[(Pinned acquisition selections)]
    Selected --> Analysis[(Financial Analysis Set)]
    RJ --> SEC[SEC filing preparation and pinned retrieval]
    SEC --> Packet[(SEC Evidence Packet)]
    Packet --> Assess[Bounded question assessment]
    Assess --> Assessments[(Complete Assessment Set)]
    Finance --> Gap[(Financial unavailability)]
    Analysis --> Ready{Memo evidence available?}
    Gap --> Ready
    Assessments --> Ready
    Ready -->|Yes| Memo[Bounded memo writer with selected evidence]
    Ready -->|Neither source| Insufficient[Insufficient evidence]
    Memo --> Saved[(Validated memo and completed ResearchJob)]
```

The pipeline passes the owned publication identities to
[memo writer](../src/app/services/research_jobs/research_memo/README.md#how-it-works).
New span-based runs include selected SEC excerpts and financial evidence in
the writer's first request. Memo publication and job completion share a transaction.

## Pipeline stages

| Stage | Action | Result |
| --- | --- | --- |
| Submission | Save the job, store optional uploads, and queue work | Pending ResearchJob and queued task |
| Synchronisation | Recover selected inputs or acquire compatible categories | Pinned statements, quote, and optional peer/TTM outcomes |
| Acquisition | Call the provider with its credentials and request policy | Credential-safe `RawProviderPayload` records |
| Bronze persistence | Store provider responses unchanged | Raw evidence and request metadata |
| Interpretation | Validate and map selected inputs | Detached provider-neutral Standardized Facts |
| Financial publication | Calculate historical and peer comparisons or record a qualifying provider gap | Immutable Financial Analysis Set or a saved unavailable outcome |
| SEC evidence | Prepare filings, run pinned queries, and select fused chunks | SEC Evidence Packet with up to configured K chunks per question |
| Question assessment | Assess each question and validate citations | Ordered Complete Assessment Set and Cited Passages |
| Memo synthesis | Use evidence from the saved outcomes under saved execution limits | Validated memo and completed ResearchJob, or terminal insufficient evidence without a writer call |

## Structure and ownership

Use this table to find the component that owns a change. Paths are linked to
source or to the package's change-point guide.

| Responsibility | Owner |
| --- | --- |
| Submit a job or resume its memo, then dispatch the worker | [submissions.py](../src/app/services/research_jobs/submissions.py) |
| Start the job, run both preparation branches, commit their outcome, and start memo writing | [pipeline.py](../src/app/services/research_jobs/pipeline.py) |
| Define allowed ResearchJob status transitions | [lifecycle.py](../src/database/crud/research_jobs/lifecycle.py) |
| Acquire provider data and interpret source-specific fields | [Provider adapters](../src/app/external_apis/adapters/README.md) |
| Define provider-neutral drafts and metric vocabulary | [Standardized Facts](standardized-facts.md) and [domain contracts](../src/app/domain/standardized_facts/) |
| Select, reuse, and publish financial evidence | [Financial evidence](../src/app/services/research_jobs/financial_evidence/README.md#common-changes) |
| Select, acquire, chunk, and embed SEC documents | [Document services](../src/app/services/documents/README.md) |
| Configure SEC queries, retrieval, and evidence selection | [SEC evidence](../src/app/services/research_jobs/sec_evidence/README.md) |
| Assess questions and publish cited results | [Question assessment](../src/app/services/research_jobs/question_assessment/README.md#common-changes) |
| Write, validate, and save the memo | [Memo service](../src/app/services/research_jobs/research_memo/README.md#common-changes) |

### Provider boundary

The shared resolver selects a provider. Its façade owns acquisition, reuse
compatibility, and interpretation. Generic services remain independent of
provider dataset names, endpoint paths, aliases, and selection policies.

FMP is the reference implementation. Its annual/quarterly history requests retain
period and requested coverage. New memo jobs default to five annual rows and five
quarterly rows per statement under the saved acquisition policy. Recovery keeps
the saved policy values when defaults change. Interpretation selects available
annual observations and newer quarters with available prior-year comparisons.
Short or duplicate-period history can leave calculation gaps. The
[statement-history contract](../src/app/external_apis/adapters/README.md#fmp-statement-history)
owns short-history, duplicate-period, and reuse rules, alongside versioned
statement, quote, Peer Set, and TTM policies.

## Operational rules

### Acquisition and reuse

[FinancialAcquisitionSynchronizer](../src/app/services/research_jobs/financial_evidence/acquisition_sync.py)
acquires each category after the job's acquisition policy is pinned. It uses
Redis locks scoped to acquisition category and company symbol.

For a new job, the saved policy controls these default reuse windows:

| Category | Default reuse window |
| --- | --- |
| Statement history | 24 hours |
| Peer Set | Seven days |
| Successful or unavailable TTM coverage | One hour |
| Quote | Fetch for every new job |

Reuse requires compatible provider identity, datasets, symbol, and complete
request coverage. Provider-specific compatibility checks stay behind the façade.
An expired window triggers a request.

Fresh requests bypass HTTP caches before saving an upstream check. Legacy
ticker-manifest synchronisation has been removed. Its tables and records remain
for compatibility.

### Evidence selection and provenance

[prepare_financial_evidence](../src/app/services/research_jobs/financial_evidence/preparation.py)
coordinates selection for an owned ResearchJob:

1. Recover the job's saved acquisition policy, or pin the default policy, under
   the ResearchJob row lock. The preparation deadline follows the saved policy's
   timeout, and the per-job preparation lock is taken after the policy is pinned.
2. Select validated statements and a usable quote, then resolve the Peer Set.
3. Record distinct peer TTM requests and the subject's TTM request before their
   provider calls. A fixed worker pool resumes pending requests.
4. Hand over to
   [Financial Analysis Set publication](standardized-facts.md#financial-analysis-set-publication).
   It interprets the saved selections into statement/quote and TTM drafts and
   interpreted peer membership.

The [acquisition repository](../src/database/crud/financial/acquisitions.py)
retains selections in short, caller-committed transactions. It does not schedule
acquisition or publish analysis. See
[selection integrity](database-design.md#key-ownership-and-integrity-rules)
for its locks and guards.

The following guarantees apply to every selected input:

- Bronze keeps raw provider evidence unchanged. Selection, parsing, units, and
  standardisation belong to interpretation and production.
- Interpretation uses only selected Bronze identities and the saved history
  window. Unrelated or interrupted, unselected payloads cannot enter the result.
- Cross-job reuse clones evidence into the new job. Repeated clones retain
  original Bronze source identities, request and observation times, and the last
  actual upstream check. Unknown historical observation times remain unknown.
- Upstream checks distinguish last-check time, content changes, reporting-period
  changes, and explicit source filing metadata. Missing filing metadata remains
  unknown. Recorded filing metadata is provenance only; no reuse rule reads it.

### Request limits and failures

The saved policy bounds HTTP concurrency, attempts per request, total outbound
attempts, and preparation time, including all six statement requests.

The optional workflow checks for a final saved outcome before starting the
preparation clock. The clock includes policy lookup, job-lock waiting, and
acquisition. It starts with the explicit or default timeout, then applies the
saved policy from the same start time. Final publication or unavailable-outcome
recording runs after the preparation window.

Failure handling distinguishes missing coverage from failed execution:

| Condition | Outcome |
| --- | --- |
| Required statement or quote coverage is unavailable from FMP | The optional workflow saves a financial unavailability reason. The required-financial workflow fails preparation. |
| The preparation deadline expires during a provider request | The optional workflow saves provider unavailability. |
| Supported SEC filing selection is empty, or SEC preparation/assessment execution fails | Preparation fails before memo writing |
| SEC keeps failing to serve an older or 8-K filing after its retries | Skip it, record it on the SEC Filing Processing Job, and prepare the rest |
| Only quarterly history is available | Preparation can succeed without annual financial or filing coverage |
| Optional Peer Set or TTM request exhausts its attempts | Retain the failed outcome as an explicit gap |
| Optional request succeeds with no coverage | Retain unavailable coverage, distinct from request failure |
| A question has partial, insufficient, or conflicting evidence | Its valid assessment counts towards complete publication |
| Local database or lock timeout, request budget exhaustion, cancellation, ownership, or evidence integrity error | Propagate the error. Invalid or mixed-provider required evidence is an integrity error. |

A required preparation failure or cancellation cancels sibling work and waits
for it to stop. Failed statement acquisition also cancels and drains sibling
requests. Request failures cannot be reused as evidence by another job.

### Publication and recovery

Provider calls and transaction boundaries remain separate:

| Boundary | Guarantee |
| --- | --- |
| Acquisition | Read sessions close before HTTP work. A provider session opens only to fetch a category, never for a pinned or cloned selection. The synchroniser owns its provider-session, clock, and lock contracts. |
| Category selection | Each category commits independently. Clones, selections, and upstream-check metadata commit together. |
| Financial publication | Save exact selected evidence and deterministic analysis atomically, with no new acquisition. Persist selected Silver TTM interpretations in this transaction. |
| Memo publication | Save validated output and complete the ResearchJob in one transaction under the current memo claim. |

`prepare_financial_evidence` first recovers a saved financial
outcome. Otherwise, it composes financial preparation and publication or
records financial unavailability.
`prepare_sec_research` returns the packet and committed Complete Assessment Set
as `SecResearchPreparation`. Preparation itself does not run the memo writer.
Financial preparation owns its Redis client and per-job lock, and passes the
client to the category synchroniser.

Recovery preserves these lifecycle rules:

| Event | Behaviour |
| --- | --- |
| Job startup | Commit startup before preparation and return immutable execution inputs. Skip missing and terminal jobs. |
| Unconfigured legacy job | Commit failure before raising the configuration error. |
| Duplicate delivery or interruption | Reuse selected inputs, successful publications, and saved memo output, including interruption before memo selection. Keep selected successes, unavailable coverage, and exhausted optional failures pinned. |
| Preparation failure after another delivery selects a memo | Lock the job and check memo selection before changing status. Preserve the memo owner's authority and terminal job state. |
| Exhausted memo-writer failure | Fail the job only under the current memo claim. |
| Old failure observed, or failure persistence unavailable | Do not invoke an unfenced pipeline failure transition. |

The [durable memo runner](../src/app/services/research_jobs/research_memo/README.md#how-it-works)
owns memo recovery and final transitions. Financial preparation returns inputs.
The publication service saves the analysis. Neither service invokes the writer.

### SEC document preparation

SEC Filing Documents are immutable, shared evidence. A ResearchJob associates
with them without owning their source bytes.

1. Resolve the ticker and apply the Filing Selection Policy to submission
   metadata. Look up all selected canonical identities together, verify reusable
   documents, and download only identities absent from the shared corpus.
   If SEC still fails to serve a document after its retries, because of a
   429, 502, 503 or 504 response or a network or timeout error, the job
   removes it from the Selected Filing Set and records it in the job's
   `unavailable_filings` with the reason. The job fails instead when the
   unavailable document is the latest selected 10-K or 10-Q, or when no
   selected document is available, and tells the user that SEC was
   temporarily unavailable for that filing. Acquisition, processing and the Pinned
   Retrieval Scope choose the latest filing with one shared order in
   [`sec_filings.py`](../src/app/domain/sec_filings.py): newest SEC
   acceptance time in UTC first, then ascending CIK, accession number and
   document name. Other download errors fail the job. Each
   filing is saved as soon as it downloads, so a rerun fetches only what is
   still missing. Downloads stop early once a required filing is unavailable
   or three filings in a row are, since SEC is then likely down.
2. Claim a policy-specific chunking operation. Verify the raw object's length
   and checksum, then parse those HTML bytes into an in-memory hierarchy.
3. Select the chunker from the resolved policy. `DOCUMENT` selects
   `SecDocumentChunker`. Unknown strategies are rejected. A numbered
   `sec_document` policy before v27 is retired, and its job fails without
   parsing. Each new chunk saves
   the citation spans projected from the same parse. For a completed operation, reuse chunks
   produced or verified by the requested parser when the stored count agrees.
   Otherwise replay the stored source bytes. Matching output keeps the original
   chunks and embeddings. Different output gets a new operation and embeddings.
   Reused chunks without citation spans get them from the replay, or from one
   parse when no replay runs.
   Each selected filing retains the parser version that produced its chunks,
   when the producing worker recorded one.

Chunking preserves the source Document. Its citation contract retains:

- Observed Item paths, including unknown-but-observed Items, headings, and anchors.
- Section-relative character offsets and source/content checksums.
- Operation provenance linking each chunk to its source Document, with embeddings
  selected separately from the immutable chunk evidence.

`sec_document/v27` fixes the boundary policy and `cl100k_base` tokenizer.
Chunks and citations saved under earlier policies stay readable. Filing table
layout reparses the saved HTML under the chunk's policy, so the memo reader
shows no table for a pre-v27 chunk. Before deploying the release that retired
v26, drain the `taskiq:sec_document:v26` stream, as described in
[runtime configuration](runtime-configuration.md). See the
[chunker](../src/app/services/documents/sec_edgar/chunker.py),
[filing parser](../src/app/services/documents/sec_edgar/filing_parsers.py),
and [Document services guide](../src/app/services/documents/README.md)
for implementation changes.

The standalone raw ingestion API uses the same acquisition and reuse path. It
ends at verified SEC Filing Documents without chunking or embeddings.

## Code and tests

Use the ownership table above to locate source changes. For focused checks:

| Area | Tests |
| --- | --- |
| Financial preparation and reuse | [Preparation](../tests/services/test_financial_preparation.py) and [acquisition reuse](../tests/services/test_financial_acquisition_reuse.py) |
| Statement history selection and calculation gaps | [Statement history](../tests/adapters/test_fmp_statement_history.py) and [memo inputs](../tests/domain/test_memo_fact_inputs.py) |
| Financial publication | [Financial Analysis Sets](../tests/database/test_financial_analysis_sets.py) |
| Pipeline lifecycle and recovery | [Financial memo pipeline](../tests/services/test_financial_memo_pipeline.py) |

Cross-job selection queries belong to the
[reuse repository](../src/database/crud/financial/acquisition_reuse.py).

Compact SEC fixture extracts are tracked and run offline in CI. A full-filing
corpus is optional for local regression investigation and is not required by the
default test suite. The
[SEC retrieval evaluation guide](../src/evaluation/sec_retrieval/README.md)
owns evaluation inputs and loading. Follow the [test guide](../tests/README.md)
for test prerequisites and isolation.
