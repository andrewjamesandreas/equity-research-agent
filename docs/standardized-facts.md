# Standardized Facts

Standardized Facts are the provider-neutral, ResearchJob-scoped data contract
between provider interpretation and memo preparation. They let agents and financial
calculations use stable inputs while retaining the lineage needed to trace a
value back to Bronze provider evidence.

## Contract boundary

```text
selected Bronze evidence
  -> provider interpretation
  -> detached statement/quote and TTM inputs
  -> deterministic historical and peer analysis
  -> Financial Analysis Set + Silver TTM snapshots
  -> financial observations with citation IDs for the memo writer
```

Provider adapters own provider-native datasets, parsing, selection, units, and
source mapping. The shared contract owns the provider-neutral draft shapes and
canonical metric names. Financial preparation acquires and selects exact Bronze
sources. Publication interprets them and saves deterministic analysis with Silver TTM interpretations.
The memo writer reads financial evidence from the job's published Financial Analysis Set.

## Fact categories and lineage

Memo inputs contain income statement, balance-sheet and cash-flow drafts plus a
quote. Each fact carries the identity and period fields appropriate to its
category, its selected values,
and `mapping_metadata` that identifies the source payload
and provider-native source details.

Financial facts keep reporting period end, filing date, and original provider
observation time separate. They retain known reporting currency, per-metric
units (`currency` for unscaled monetary amounts and `shares` for share counts),
and an explicit duration interval when supplied by the source. Unknown currency
and duration stay unknown. Period basis distinguishes annual flows and
point-in-time balances; a quarter label alone establishes neither discrete nor
cumulative cash flow. Diluted weighted-average shares have their own metric;
the existing `shares_outstanding` mapping is unchanged.

The canonical vocabulary lives in
[metrics.py](../src/app/domain/standardized_facts/metrics.py). The immutable
draft shapes live in [drafts.py](../src/app/domain/standardized_facts/drafts.py);
[memo.py](../src/app/domain/standardized_facts/memo.py) owns statement/quote
readiness and calculation gaps. Treat those as the contract's source of truth
rather than copying field lists into this guide.

## Access for memo preparation

### Active financial preparation

The selected statements must include income, balance-sheet, and cash-flow data
for the same company, fiscal year, period label, and reporting end. The quote
must identify that company and have a positive, finite price. Newer partial
periods remain available with explicit calculation gaps. A period also has a
gap when statement currencies or flow durations are unknown or incompatible.

[`FinancialPreparationService`](../src/app/services/research_jobs/financial_evidence/preparation.py)
acquires and saves these selections, then hands over to publication.
[`publish_or_recover_analysis_set`](../src/app/services/research_jobs/financial_evidence/preparation.py)
interprets them for publication. Acquisition also interprets the subject's
statements and quote as an early coverage gate, and the Peer Set to choose TTM
requests, but the published set is built only from publication's interpretation.
It builds the neutral statement/quote inputs, interpreted Peer Set membership, TTM fact drafts, and exact saved
acquisition outcomes from selected Bronze evidence, using the saved history
window. See [recoverable acquisition](data-engineering-pipelines.md#operational-rules)
for recovery and request limits.

### Pure calculation inputs

The pure [historical income analysis](../src/app/domain/financial_analysis/README.md#historical-income-analysis)
consumes `MemoFactInputs.financial_drafts` directly. Its versioned results retain
copied scalar inputs, period and unit metadata, Bronze references, and explicit
calculation exclusions. The same contract supports
[cash-flow and liquidity analysis](../src/app/domain/financial_analysis/README.md#cash-flow-and-liquidity-analysis).
Signed-capex reconciliation requires an explicit provider-neutral sign convention
in mapping metadata; unknown conventions remain gaps. These pure functions do
not open read sessions or select provider data.

## Financial Analysis Set publication

### Publication prerequisites

[`publish_or_recover_analysis_set`](../src/app/services/research_jobs/financial_evidence/preparation.py)
publishes one immutable selected Financial Analysis Set per owned ResearchJob.
If the job already has a set or a recorded unavailability, it returns that
outcome instead. Financial preparation calls it after selecting required statements, quote, one final Peer Set outcome and all subject
and peer TTM outcomes. The TTM companies must be exactly the subject from the
selected statements and every Peer Set request symbol. No acquisition or HTTP
runs here.

### Saved content and coverage gaps

The publication saves the complete preparation, original selected source
responses and times, real Silver TTM identities, historical income/cash-flow
calculations, all supported peer comparisons and explicit gaps. A failed Peer Set
retains its failure rather than invented empty membership. A successful empty
Peer Set still has the complete per-metric comparison. Unknown flow duration
remains a calculation exclusion. Source reporting ends, filing dates, original
observation times and publication time remain distinct.

### Replay and owned evidence reads

Silver TTM interpretations and Gold readiness commit atomically. Concurrent or
identical publication reuses the selected set and Financial Evidence Reference
identities; changed inputs conflict. The
[analysis set repository](../src/database/crud/financial/analysis_sets.py)
methods `get_for_research_job` and `get_evidence` return detached contracts.
Reads verify original
schema, digest, complete reference manifests, ownership and retained source
content. They recover saved formulas and contributors without provider
reinterpretation or recalculation. Reference reads accept only the exact selected
set and one of its allowed identities, returning the observation/result and full
source context. The active pipeline publishes this set before selecting memo
inputs; memo loading and evidence reads recover the saved publication.

## Optional TTM snapshots

[`TtmFactSnapshotDraft`](../src/app/domain/standardized_facts/ttm.py) is the
separate contract for subject and peer TTM evidence. It has no required fiscal
year or period end. The neutral metric vocabulary distinguishes monetary totals,
per-share values, fractional ratios and yields, valuation multiples, and days.
Each measure retains its provider field, definition source, usability status,
and comparison rule; the snapshot identifies the exact Bronze response and row.
Unknown currency and reporting dates remain unknown. Unsupported fields and
missing or invalid values retain explicit reasons alongside available measures.

### Comparison eligibility

Comparison eligibility describes a numerical candidate, not economic
comparability. Monetary candidates additionally require known currency; later
peer comparison must verify compatible currency, units, and definitions. Size
and per-share denomination still limit interpretation. Nonpositive valuation
multiples remain available individually but are excluded from median candidates.
Signed yields, returns, working capital and cycle durations retain their signs.
EV/FCF, equity FCF yield, FCFE and FCFF remain separate provider measures.

## Adding or changing a fact

1. Add or revise the canonical vocabulary and provider-neutral draft contract.
2. Update the relevant provider interpretation so it selects, validates, and
   maps the value with Bronze lineage.
3. Update Financial Analysis Set publication and its owned evidence reads if the
   memo needs the new value. A change to TTM interpretation semantics requires
   a new catalogue version.
4. Test the resulting interpretation and published evidence at the changed boundary.

Do not add provider-specific names or endpoint policy to this contract. Do not
make a model or agent depend on a Silver repository to bypass fact access.

For acquisition, reuse, and production orchestration, see
[data-engineering pipelines](data-engineering-pipelines.md). For the detailed
provider seam, see the [provider adapter guide](../src/app/external_apis/adapters/README.md).
