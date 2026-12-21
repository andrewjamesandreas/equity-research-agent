# Design an SEC EDGAR ingestion pipeline

Use this skill when designing the pipeline that turns SEC EDGAR filing
documents into durable, traceable inputs for later research. It does not decide
which filings are investment-relevant, interpret their content, or choose a
workflow framework.

## Design target

The pipeline accepts a defined filing scope, acquires the selected SEC Filing
Documents, preserves their source bytes, and produces Filing Chunk Sets and
policy-specific embeddings with traceable source provenance.

For changes to parsing, chunking, or representation reuse, read
the [pipeline operational rules](../../../docs/data-engineering-pipelines.md#operational-rules),
the [document services ownership map](../../../src/app/services/documents/README.md),
and the [representation policy guide](../../../src/app/services/documents/regulatory_filings/README.md).
HTML parsing belongs to the versioned chunking workflow. The durable prerequisite
is the verified raw Document; parsed sections are an in-memory input to chunking.

Design these responsibilities and their hand-offs:

| Responsibility | Input | Output |
| --- | --- | --- |
| Identity resolution | Ticker or issuer identifier | Canonical CIK and registrant metadata |
| Filing discovery | CIK and time range | Candidate filing metadata and public-availability time |
| Scope selection | Caller policy | Explicit accession and document work set |
| Reconciliation | Selected documents and existing job/operation records | Missing or incomplete work under the saved policies |
| Acquisition | Document identity | Immutable SEC Filing Document with raw bytes and provenance |
| Document Chunking | Verified raw Document and resolved Chunking Policy | Parse in memory, then atomically publish one complete Filing Chunk Set |
| Embedding | Completed chunks and resolved Embedding Policy | Independently resumable Filing Chunk Embeddings |
| Reporting | SEC Filing Processing Job and its selected documents | Terminal processing summary with counts and failure detail |

## Invariants to establish

- Use `CIK + accession_number` as filing identity; use a document identity
  beneath the accession for primary documents and exhibits.
- Preserve raw source bytes before any parser or chunker runs.
- Keep filing/report dates distinct; use acceptance time or filing date for
  point-in-time availability.
- Treat amendments as separate accessions.
- Make every stage idempotent, retryable, observable, and recoverable.
- Keep filing selection and document interpretation outside the pipeline.
- Keep structured XBRL fact normalization separate from document ingestion.

## Reference routing

Load only the references needed for the design question at hand.

| Design question | Reference |
| --- | --- |
| What identities and metadata come from SEC submissions? | [Retrieve SEC Submission Metadata](./references/retrieve-sec-submission-metadata.md) |
| How should historical or `as_of` discovery work? | [Discover Historical Submissions Metadata](./references/historical-submissions-metadata.md) |
| What should the caller provide as filing scope? | [Filing Selection Policy](./references/required-filings.md) |
| How should stages resume and coordinate? | [Reconcile Filing Manifest](./references/reconcile-filing-manifest.md) |
| What must the shared SEC transport guarantee? | [SEC HTTP Client](./references/sec-http-client.md) |
| How should archive documents and exhibits be discovered? | [Inspect Filing Document Index](./references/inspect-filing-document-index.md) |
| What is required to retrieve and preserve raw documents? | [Retrieve and Validate Filing Documents](./references/retrieve-and-validate-filing-documents.md), [Store Raw Filings and Manifest](./references/store-raw-filings-and-manifest.md) |
| What must parser and chunker outputs preserve? | [Parse Filing Documents](./references/parse-filing-documents.md), [Chunk Filing Documents](./references/chunk-filing-documents.md) |
| How should versions, failure, and completion behave? | [Ingestion Lifecycle](./references/ingestion-lifecycle.md) |
| What proves the design works? | [Test SEC EDGAR Ingestion](./references/test-sec-edgar-ingestion.md) |
