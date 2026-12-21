# Document services

This package turns SEC filings into searchable, citable evidence. It stores
each filing's raw HTML, parses it into Items, and splits each Item into
token-bounded chunks with saved citation spans. Then it embeds the chunks.
Callers get plain result objects, never stored files, database rows, or raw
vectors.

## Follow the flow

Three triggers start work here. The two
[SEC endpoints](../../../../docs/api.md#sec-filing-processing-job-endpoints)
require an operator-trusted account. ResearchJobs, including trial jobs,
prepare their SEC evidence through the third trigger.

```text
POST /sec-filings/ingest
└── ingest_filings

POST /sec-filing-processing-jobs
└── submit_sec_filing_processing_job
    └── Taskiq: run_sec_filing_processing_task
        └── run_sec_filing_processing_job

ResearchJob SEC preparation: prepare_sec_evidence
└── run_sec_filing_processing_job

run_sec_filing_processing_job
├── select the Filing Set and store or reuse each raw document
└── for each document
    ├── ensure_chunked: parse → chunk → citation spans
    └── ensure_embeddings
```

`ingest_filings` only stores raw documents; it creates no processing job.
ResearchJob preparation calls the runner in process when its linked job is
still pending. A processing job uses the chunking and embedding policies saved
on it, never the current defaults.

| Step | Module | Entry point |
| --- | --- | --- |
| Store or reuse raw filings | [ingestion.py](sec_edgar/ingestion.py) | `ingest_filings`, `SecFilingIngestionService` |
| Submit, read, and run a processing job | [processing.py](sec_edgar/processing.py) | `submit_sec_filing_processing_job`, `read_sec_filing_processing_job`, `run_sec_filing_processing_job` |
| Parse a filing into Items | [filing_parsers.py](sec_edgar/filing_parsers.py) | `SecFilingHtmlParser`, `filing_parser_for_policy` |
| Chunk a filing | [chunker.py](sec_edgar/chunker.py) | `RegulatoryFilingChunkingService.ensure_chunked` |
| Project citation spans | [chunk_citation_spans.py](sec_edgar/chunk_citation_spans.py) | `with_citation_spans` |
| Embed chunks | [embeddings.py](sec_edgar/embeddings.py) | `SecFilingEmbeddingService.ensure_embeddings` |
| Show filing tables | [filing_display.py](sec_edgar/filing_display.py) | `project_filing_tables` |
| Define the embedding ports | [contracts.py](contracts.py) | `EmbeddingAdapter`, `EmbeddingClaimRenewer` |
| Define representation policies | [regulatory_filings](regulatory_filings/README.md) | `policies.py` |

Three readers use the saved evidence:

- [SEC evidence retrieval](../research_jobs/sec_evidence/README.md#how-it-works)
  searches the embedded chunks of a job's Selected Filing Set.
- [Question assessment](../research_jobs/question_assessment/README.md#span-id-citations)
  reads each chunk's saved citation spans through `saved_citation_spans`, or
  reparses the filing with `parse_verified_filing` and `project_verified_chunk`.
- The memo reader's [filing table API](../../api/filing_tables.py) calls
  `project_filing_tables`.

## Dependency direction

`services/research_jobs` imports this package. This package never imports
`research_jobs` directly, and `just imports-check` enforces that. One indirect
edge remains: [processing.py](sec_edgar/processing.py) imports two repositories
that import `research_jobs` contracts. The SEC processing job repository reaches
`sec_evidence.retrieval_configuration`. The submission pause reaches
`question_assessment` through the memo interruption repository. Those database
imports are listed exceptions; see
[package dependency direction](../../../../docs/database-design.md#package-dependency-direction).
The embedding ports in [contracts.py](contracts.py) import no concrete adapter;
providers and the database claim renewer satisfy them structurally.

## Parse and chunk a filing

`SecFilingHtmlParser` implements `sec_document/v27`, the only parser release
the worker runs. It opens a section at each Item heading in the body of a 10-K,
10-Q, or 8-K filing, including headings in layout tables. It skips tables of
contents, so navigation entries don't open duplicate sections. For a missing
quarterly Item, it can follow the filing's contents link to the body. The
[parser evaluation](../../../evaluation/sec_parser/README.md) measures these
rules.

`SecDocumentChunker` splits each Item into token-bounded chunks that keep its
section path and source heading. The chunking service records the parser
version it runs. A run that reuses chunks inherits their recorded version.

The service records a permanent failure for duplicate chunk positions, a 10-Q
with no chunks, or an empty filing under a
[parser release](regulatory_filings/README.md#add-a-parser-release) that
requires nonempty output. A one-section 10-Q whose contents table lists several
Items gets a review finding instead. Evidence saved under
[retired parser releases](regulatory_filings/README.md#retired-parser-releases)
stays readable, but the memo reader shows no filing table for it.

These checks sit on top of `parse_and_chunk` in
[chunker.py](sec_edgar/chunker.py), the single parse-and-chunk sequence. It
parses with the policy's parser, rejects an unsupported strategy, chunks the
filing, and attaches citation spans. It applies none of the checks above. The
[parser evaluation](../../../evaluation/sec_parser/README.md) and the
[chunking time benchmark](../../../evaluation/chunk_time_benchmarking/README.md)
call it, so they measure what the worker produces, including empty and
duplicate output.

## Reusing a saved filing

Each processing job uses one chunking operation per filing, and a different
chunking policy gets its own operation. If a completed set already exists under
the same policy, and it is recorded as checked against the requested parser
with a valid chunk count, the worker reuses it as is.

Otherwise the worker reads the stored filing, checks its length and checksum,
and parses it again. It then compares the new chunks with the saved ones:
section paths, positions, text, source metadata, and offsets. If they match
exactly, the existing chunk IDs and embeddings stay. If they differ, or the
saved chunk metadata can't be read, the worker saves a new generation of chunks
and embeds them as usual. Older jobs and citations keep their original
evidence. If the filing can't be verified or parsed, preparation fails and the
previous set stays intact.

Reuse also adds citation spans to chunks saved before spans existed. When the
worker reparses, it takes the spans from that parse. When it reuses a set
without reparsing, it parses the filing once to add spans, but only if none of
the chunks has any. The write fills only empty `citation_spans`, so two workers
reusing the same set at once write the same result. If the filing can't be
read, the chunks are reused without spans and question assessment reparses the
filing later.

## Citation spans and filing tables

Chunking projects each new chunk's table rows, explicit `<th>` headers, units,
footnotes, and nearby text onto exact chunk ranges. It saves them with the
chunk as `filing-structure/v3` citation spans. A chunk whose structure cannot
be projected exactly saves none. Readers also accept saved
`filing-structure/v2` spans. Two spans from the same table were near each
other in the filing; that alone doesn't mean one supports the other. [Span ID citations](../research_jobs/question_assessment/README.md#span-id-citations)
explain which spans the model can select.

`project_filing_tables` reparses verified saved HTML for the memo reader. It
keeps cell spans, header groups, and exact chunk ranges, and shows units printed
beside the table. Clipped or ambiguous tables remain available as stored text.
Nested tables and unsupported rows that overlap the selected chunk fail
explicitly.

## Local embedding models

[`SentenceTransformersEmbeddingAdapter`](sec_edgar/embeddings.py) loads models
lazily off the event loop. Each adapter caches successful loads by model name,
exact revision, and embedding dimension. Failed construction leaves no cache
entry, so a later call can retry.

ResearchJob preparation creates one adapter that embeds both the filings and
the fixed queries, and releases it before Question Assessment begins. Recovery
creates a fresh adapter and can reuse completed documents and packets without
loading a model. Standalone processing and evaluation calls keep their own.

Each Python process builds one model at a time, across all adapters. The
model loader changes process-wide PyTorch settings, and two loads at once can
leave a model unusable. Encoding isn't limited this way: each adapter keeps its
own model and encodes independently.

`SecFilingEmbeddingService` claims embeddings and renews the claims while it
loads and encodes. The [embedding claim rules](../../../../docs/database-design.md#embedding-claims)
cover timing, renewal, and recovery.

## Related guides

SEC parser, retrieval, and chunk timing [evaluations](../../../evaluation/README.md)
live outside this package. [Database design](../../../../docs/database-design.md#sec-documents-and-processing)
owns document identity, chunking operations, and immutable chunks.
