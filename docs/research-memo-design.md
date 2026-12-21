# Research memo design

The Research Memo is the saved final output of a ResearchJob. One bounded writer
uses the published Complete Assessment Set and any selected Financial Analysis
Set to return cited prose, explicit assumptions and a ranked Research Backlog.
This guide owns that cross-module design; the
[memo service guide](../src/app/services/research_jobs/research_memo/README.md)
owns implementation details, versioned contracts and change points.

Follow the [user flow](user-flow.md) to run a memo.

<a id="planned-support-for-optional-financial-data"></a>

## Optional financial data

The `financial_memo/v2` workflow automatically tries Financial Modeling Prep
(FMP) alongside SEC assessment. If the subscription excludes the company or the
service credential expires, the worker publishes a filings-only memo when SEC
evidence supports it. The worker records credential failures for operators and
reports an unexplained access denial when its cause is unknown.

Financial preparation and SEC preparation start concurrently. The financial
preparation deadline runs from the start of each attempt (120 seconds by default). If SEC finishes first, financial preparation
can use the remaining time. A definitive provider denial ends the wait early.
If provider requests time out, use the SEC evidence. Database or lock failures,
invalid evidence, and cancellation retain their existing failure or recovery
handling. Each SEC question keeps its own saved execution limits. The API
caller wait has a separate timeout.

The writer uses the saved assessments and their Cited Passages throughout
a filings-only memo, including for financial figures disclosed in the filings.
Include Relative Valuation only when the selected FMP evidence supplies the
same comparable trading multiple for the company and at least one named peer.
One or two eligible peers support individual comparisons. A median for a metric
requires at least three eligible peers. When the section is omitted, include
one short sentence about the missing comparison in the supporting notes.
When the Financial Analysis Set is available, the writer can use its statement
history and charts even if peer data is missing.

When SEC assessment completes with zero Cited Passages and a Financial
Analysis Set is available, publish a memo based on the financial evidence.
State this prominently at the start. Identify the actual reporting periods of
the financial statements used and explain that the filing analysis produced
no citable evidence. Keep the observation date of a market quote or
trailing-twelve-month metric distinct from a statement's reporting period.
For example, a memo using FY2025 statements and Q1 2026 figures could open
with “This memo uses reported financials for FY2025 and Q1 2026. Our analysis
of the filings produced no citable evidence.”

If there is also no Financial Analysis Set, skip the writer. Show
**Insufficient evidence** in job history and return the same reason in the API.
Explain that filings were found but the research questions produced no citable
evidence for a memo. Omit the **Open memo** action. The accepted job consumes
one allowance unit under the existing policy. Count Cited Passages across the
whole Complete Assessment Set. An assessment with insufficient evidence for
its question can still supply a cited fact.

The job retains which evidence the writer received. Resuming an interrupted
memo uses that same selection even if FMP coverage changes. Existing jobs
keep their original workflow and evidence. Workers run and resume only
`financial_memo/v2` jobs. Jobs pinned to any other workflow fail at start, and
their saved memos stay readable. A Financial Analysis Set still requires a usable
quote. Financial figures drawn from SEC evidence come from Cited Passages.

## Purpose and evidence

The memo explains the business. It covers the business model, segments and
customers, revenue drivers, costs and capital needs, competition, management's
explanations, management quality, financial performance, relative valuation,
business outlook including management guidance, risks and unresolved questions.
These sections remain visible when evidence is insufficient, with explicit gaps.

The writer uses the saved Complete Assessment Set and its owned Cited Passages
from SEC filings. When selected, the Financial Analysis Set preserves statement
and quote observations, historical calculations, supported peer TTM comparisons,
source times and explicit coverage gaps.
The SEC input seam is documented in the
[question assessment guide](../src/app/services/research_jobs/question_assessment/README.md).
Assessment findings, conflicts, missing information, and limitations are inputs
to synthesis. Exact citation validation establishes traceability, not semantic
support or completeness.

The writer receives complete assessment summaries and any selected financial
publication upfront. The
[financial writer instructions](../src/app/agents/prompts/memo_writer_financial_instructions_v8.md)
own the detailed synthesis requirements.

The writer starts after SEC has published its assessments and the financial
outcome is durable. It interprets selected historical calculations and relative
valuation, preserving period, currency, definition and peer-comparability limits.
A subject premium or discount requires a comparable subject TTM metric.

## Job outcome

New submissions pin `financial_memo/v2`. Validated memo publication, authoritative
references and ResearchJob completion commit in the same transaction. Exhausted
writer failure records diagnostics and fails the job under the current unexpired
memo claim. Cancellation preserves recoverable work. Stale attempts cannot
conclude a newer delivery's job. An SEC preparation or local integrity failure
cancels and drains sibling work before memo execution.

Claims commit before model calls, and each outcome is saved in a separate short
transaction. One saved configuration bounds provider retries, output correction,
requests, tokens, byte sizes and total invocation time. Redelivery reuses
successful publications and saved memo output, waits for a live claim without
holding a session, or reclaims expired work with its original inputs and settings.

The owned `GET /research-jobs/{id}/memo` endpoint returns the saved memo,
assumptions, ranked backlog and cited passages. Financial evidence includes the
complete Financial Analysis Set when selected. Successful `POST /analyze?wait=true`
returns the same saved response. Reads start no generation. See the
[API guide](api.md) for ownership, status and missing-result behavior.

## Claims and assumptions

Material claims distinguish reported facts, management explanations, analytical
inferences, and assumptions. Material claims cite permitted SEC or financial
evidence. Inferences and assumptions explain their basis, uncertainty, and
implications in natural prose. Unsupported premises are explicit rather than given fabricated
support. Management guidance is attributed as an expectation or target, distinct
from observed results.

Material assumptions explain how they influence our interpretation, including
interacting factors and alternative interpretations where relevant. There are no
mandatory binary "if false" fields or conclusion identifiers. Assumptions are
included where needed for reasoning, rather than invented to fill sections.

### Agreed reference checks

Application validation checks that every reference belongs to the permitted
Complete Assessment Set or selected Financial Analysis Set. Structured output
validation enforces required fields and valid types. These checks establish
structure and citation reference integrity; semantic support remains a model
judgment.

The writer cites existing evidence identifiers only. The application derives the
owning assessment and authoritative SEC metadata from stored Cited Passages and
resolves financial observations and calculation provenance from the saved
Financial Analysis Set. The writer supplies no source metadata or separate
citation list.

Both permitted namespaces are fixed before generation. Inline citations use
`[[passage:<uuid>]]` for SEC evidence and `[[financial:<uuid>]]` for financial
evidence, with hyphenated UUIDs. Both markers are allowed in the memo and every
natural-language assumption or backlog field. Malformed reserved prefixes,
unknown identifiers and IDs used in the wrong namespace fail validation.
The writer cannot create passages or financial evidence. Valid markers and prose
remain intact.

Pydantic checks required fields, nonblank text and rating enums. A separate pure
reference checker validates marker syntax and permitted membership without
database or model calls. Correctable structure and reference errors return to the
writer within saved correction limits. Ownership and retained-state integrity
failures abort the invocation.

### Memo representation

The writer returns a conventional prose memo in Markdown, with headings,
paragraphs, bullets where useful, and explicit references to permitted evidence
identifiers. The application displays the prose as written rather than assembling
it from individual structured statements. Explicit assumptions and the ranked
research backlog accompany the memo as structured data.

Assumption explanations remain natural language within the structured output.
The output fields are `research_memo`, `assumptions`, and
`ranked_research_backlog`. An empty assumption list is valid. Each included
assumption has four required nonblank fields: `premise`, `basis`, `uncertainty`,
and `implications`.

## Management assessment coverage

Requested dimensions include capital allocation performance, ROCE and ROE and
their changes over management's tenure; compensation structure, equity ownership,
and alignment of realized pay with business performance; board turnover; disclosed
scandals and legal risks; experience and founder status; transparency about
problems, clarity of communication, and explicit targets.

These are desired assessment dimensions, not assurances that the existing
evidence covers them. The checked-in
[champion-v6.yaml](../src/app/services/research_jobs/sec_evidence/configurations/champion-v6.yaml)
limits retrieval to at most one 10-K, one 10-Q and one 8-K; preparation still
completes every document in the Selected Filing Set. Its `sec-core-v3.yaml`
Question Set has no dedicated questions
for executive incentives, ownership, founder status, board turnover, or
tenure-based ROCE/ROE. Missing coverage must remain explicit; upstream coverage
is bounded by the pinned Question Set and selected publications.

Management characteristics are strong indicators on which the memo may take a
view. For example, evidence of little or no CEO equity ownership may support a
negative alignment flag for investigation. Distinguish the observed characteristic
from the resulting judgment, explain its basis, and retain uncertainty. Missing
ownership evidence is not evidence of no ownership. The writer takes a reasoned
view rather than applying a mandatory numeric management score.

## Review boundary

Production has one writer invocation and no reviewer or rewrite stage. Structural
and reference validation can request bounded corrections within that invocation.
The separately invoked [extraction-quality evaluation](../src/evaluation/sec_extraction/README.md)
reviews question assessments against synthetic rubrics; it does not review or
rewrite production memos.

## Research backlog

Impact means the potential to materially change our view of business economics,
durability, risks, management quality, or business outlook. Each item records
impact and current uncertainty separately as high, medium, or low, explains the
rating, and describes how different answers would change the conclusion.

Rank impact first, then uncertainty within each impact tier. Include the evidence
needed to resolve each item. Target material issues affecting business
understanding; omit questions with limited business impact.
Each backlog item records `question`, `impact`, `uncertainty`, `rationale`,
`evidence_needed`, and `possible_implications`. Both ratings use the string enum
values `low`, `medium`, and `high`. Application sorting preserves original order
for equal ratings; there is no writer-supplied integer rank. An empty backlog
is valid when no material follow-up is needed.

Domain terms are defined in the [domain glossary](../GLOSSARY.md). For concrete
writer, persistence, input and validation changes, follow the memo service's
[common changes table](../src/app/services/research_jobs/research_memo/README.md#common-changes).
