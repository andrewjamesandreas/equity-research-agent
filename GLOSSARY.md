# Glossary

These are the domain terms used across the code and documentation. A
capitalised term in any guide, such as Cited Passage or ResearchJob, means what
it says here.

## Data Layers

**Bronze Layer**:
Raw provider evidence and request metadata. It is an
ingestion layer and is never accessed directly by agents.

**Silver Layer**:
Traceable, selected, and cleaned Standardized Facts derived
from Bronze evidence; it supplies provider-neutral financial analysis inputs.

**Gold Layer**:
Structured research artifacts, including Question Assessments, Financial Analysis
Sets and Research Memos.

## Ingestion Concepts

**Document**:
One immutable, object-backed source document with a stable
content checksum and acquisition provenance. Document types specialize this
identity with source-specific metadata.
_Avoid_: Blob, file record, generic artifact

**Provider Payload**:
One raw response from an external-provider endpoint,
with the request metadata needed to interpret it. It belongs only in Bronze;
selection, parsing, and unit interpretation happen in Silver production.

**SEC Filing Document**:
A Document specialization representing one raw
document within an SEC filing, identified by its canonical ten-digit CIK,
canonical hyphenated accession number, and plain SEC document name. Form
type and filing date describe it but do not change its identity. The same
identity cannot represent different raw bytes. An SEC Filing Document is
reusable evidence that may be associated with many ResearchJobs.
_Avoid_: Filing, Bronze SEC document

**Filing Chunk Set**:
The complete, immutable collection of chunks derived
from one SEC Filing Document under one resolved Chunking Policy. A partial
collection is not a valid Filing Chunk Set.
_Avoid_: Chunk batch, partial chunk set

**Regulatory Filing Chunking Operation**:
The durable lifecycle of producing
one Filing Chunk Set from an entire SEC Filing Document under one resolved
Chunking Policy. Retries are attempts to complete the same operation.
_Avoid_: Chunking run, chunk batch

**Filing Chunk Embedding**:
One policy-specific vector representation of one
immutable filing chunk. Its lifecycle is independently resumable; completed
embeddings remain valid when another chunk's embedding fails.
_Avoid_: Document embedding, embedding batch

**SEC Filing Processing Job**:
One durable, ticker-scoped request to acquire
selected SEC Filing Documents and make their chunks and embeddings ready
under resolved policies. It can be requested independently or serve one
ResearchJob. Each new request is a new job, but repeated execution of the
same ResearchJob keeps its original job. Jobs reuse existing immutable SEC
Filing Documents and compatible processing results; the resulting public
SEC evidence remains shared across users.
_Avoid_: ResearchJob, SEC task

**Selected Filing Set**:
The complete set of SEC Filing Documents returned by
the resolved Filing Selection Policy for one SEC Filing Processing Job. Every
selected document must finish chunking and embedding for the job to complete;
documents excluded by policy are not failures. A document SEC keeps failing to
serve leaves the set and is recorded on the job as unavailable, unless it is
the newest selected 10-K or 10-Q, which fails the job. The set can be empty even
when the processing job completed successfully.
_Avoid_: Required filings, recent filings

**Pinned Retrieval Scope**:
The immutable subset of a ResearchJob's Selected
Filing Set searched by every SEC evidence query and method. It chooses up to
the configured count per form by SEC acceptance timestamp at or before the
saved submission time. Preparation still completes every selected document.
Historical configurations without this policy search their full selection;
evaluation uses its caller-supplied exact document set.
_Avoid_: Selected Filing Set, latest corpus

**SEC Evidence Question Set**:
An approved, versioned collection of research
questions and the fixed searches used to find filing evidence for them. It
belongs to the investment framework, not to an individual ResearchJob.
_Avoid_: Database question catalogue, agent-generated question list

**SEC Evidence Packet**:
The complete, cited results of running one SEC
Evidence Question Set within one ResearchJob's Pinned Retrieval Scope (or
its full Selected Filing Set for historical configurations). An empty
search result can be part of a complete packet; a failed search cannot.
_Avoid_: Partial packet, generated answer

**Question Assessment**:
An application-identified answer, cited factual
findings and completeness judgment for one pinned SEC evidence question and
its existing answer guidance, immutable once completed within its Question
Assessment Batch. Citation validation verifies exact locations,
provenance and reference integrity; support and completeness remain the
agent's judgment. It can validly report insufficient or conflicting evidence.
_Avoid_: Verified answer, retrieval score

**Cited Passage**:
One application-identified exact excerpt in one selected
stored filing chunk, with a nonempty half-open Unicode code-point range and
authoritative document, chunk, section and chunking provenance. Support across
chunks uses separate passages, including table headers and qualifications.
Its durable Gold identity links the assessment, owned packet/question, stored
chunk/operation pair and SEC Filing Document. The citation snapshot preserves
authoritative provenance; findings retain ordered passage references.
_Avoid_: HTML byte range, fuzzy quotation, concatenated source range

**Standardized Fact**:
A traceable, cleaned, selected value or record in
Silver that the system treats as usable analysis input. A Silver row may
contain multiple scalar Standardized Facts derived from Provider Payloads.

**Question Assessment Batch**:
One application-identified, pipeline-selected
assessment run for a ResearchJob and its published SEC Evidence Packet. It pins
the exact Question Set and assessment configuration; recovery uses those snapshots.

**Complete Assessment Set**:
The immutable readiness publication for one
Question Assessment Batch, containing exactly one validated durable assessment
per pinned question in Question Set order. Partial, insufficient-evidence and
conflicting-evidence judgments count as completed results. Its owned read
interface and cited passages supply SEC evidence for Research Memo synthesis.

**Question Execution**:
The separate execution record for one question in a
Question Assessment Batch, with application-owned execution and attempt
identities, exact saved input/digest and its current execution outcome.

## Traceability

**ResearchJob**:
A discrete instance of investment research for one ticker, with its selected
evidence, analysis and outcome. Current jobs conclude with a Research Memo.

## Business Research

Terms for current memo research. The [user flow](docs/user-flow.md) describes
active behavior and the [memo design](docs/research-memo-design.md) explains its
evidence and output boundaries.

**Market Price**:
The observed publicly traded price per share.

**Research Memo**:
The final research output for a company. It explains the business, financial
performance, risks, and unresolved questions using the available filing
evidence, financial analysis, or both, with explicit assumptions and no trade
recommendation.

**Research Memo Writer**:
The agent that synthesises saved Question Assessments, their Cited Passages,
and any selected financial analysis into a Research Memo.

**Relative Valuation**:
An assessment of a company's trading multiples against selected peers,
interpreted in the context of business characteristics and financial performance.

**Peer Set**:
The companies returned by the data provider as peers for the subject company in
one ResearchJob. Membership does not establish comparable business economics or
the availability of every comparison metric.

**Financial Evidence Reference**:
A reference connecting a material financial claim to the underlying reported or
provider-supplied figures and their periods and sources. For calculated results,
it also identifies the calculation basis and contributing observations.

**Financial Analysis Set**:
The complete selected financial observations, calculations, peer comparisons,
and explicit coverage gaps for one ResearchJob. Optional missing data does not
make a published set incomplete.

**Research Backlog**:
Questions and follow-ups arising from memo synthesis or review, ranked by their decision
impact and current uncertainty. Impact is the potential to materially change our
view of business economics, durability, risks, management quality, or outlook.

**Reported Fact**:
A material statement of what the filings report, with supporting source evidence.

**Management Explanation**:
Management's attributed interpretation of a result, cause, or business condition;
the attribution does not establish the explanation as fact.

**Analytical Inference**:
A conclusion drawn from evidence, with an explicit basis and conditions that
could invalidate it.

**Memo Assumption**:
A premise used in the memo whose truth is not established by the available
evidence, with its basis, uncertainty, and influence on interpretation explained
in natural language.

**Management Guidance**:
Management's stated expectations or targets for future business performance,
attributed to management and distinct from observed results.
