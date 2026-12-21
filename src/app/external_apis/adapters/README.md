# Provider adapter modules

This guide describes the adapter seam for external data providers. Its purpose is
to give callers one small, stable interface while keeping provider-native HTTP,
datasets, selection rules, and interpretation logic local to the provider that
owns them.

The current FMP package is the reference implementation, not a template that
every provider must reproduce file-for-file.

## Package shape

Shared adapter concerns live directly in `app.external_apis.adapters`:

| Owner | Responsibility |
| --- | --- |
| `resolver.py` | Select the provider and construct its private dependencies. |
| `errors.py` | Construct provider-neutral interpretation failures. |
| `<provider>/` | Own provider-native acquisition, selection, and interpretation. |

`resolver.py` is the composition module. Callers use it to obtain a concrete
provider for fresh acquisition or for interpreting durable Provider Payloads;
they must not import a provider's internal modules. It owns provider identity
dispatch and construction of provider-private dependencies such as credentials
and HTTP clients. FMP sends its key in the `apikey` request header, never the
URL, so request URLs, HTTP error text and saved failure details cannot carry it.

`errors.py` owns failures shared across providers. Its interface accepts the
Provider Payload (when available), provider identity, domain, dataset, and a
reason, then produces the system's structured Silver-processing error. It must
not import provider-specific datasets, aliases, or selection policies.

## A concrete provider package

Expose only the deliberate provider interface from `<provider>/__init__.py`.
For FMP this is `FMPProvider`, `AcquisitionScope`, and `FMPDataset`. The façade
is the provider package's external seam: it owns the stable methods callers
need, and delegates its implementation to local modules.

Use small modules when a responsibility has enough policy or change pressure to
benefit from locality. Common examples are:

| Example file | Responsibility |
| --- | --- |
| `__init__.py` | Export the public interface. |
| `<provider>.py` | Compose the façade. |
| `acquisition.py` | Own HTTP, retries, safe request metadata, and reuse compatibility. |
| `catalog.py` | Define datasets, endpoints, and source-field maps. |
| `validation.py` | Share provider-local validation. |
| `lineage.py` | Share Provider Payload lineage helpers. |
| `<capability>.py` | Interpret one independently changing capability. |

These filenames are examples, not requirements. A provider with only one
simple endpoint can keep its implementation in its façade. Conversely, a
provider with several independently changing capabilities should split them so
that changes remain local.

Name capability modules for what the provider supplies, not for a presumed FMP
taxonomy. `financial.py` and `market.py` hold FMP statement and quote mapping; a sentiment
source might instead have `sentiment.py`, `articles.py`, or `issuer_coverage.py`.
Do not create empty financial or economic modules merely to match another
provider.

## Interfaces and responsibilities

The provider façade should remain deep: callers learn a small interface while
the package hides provider-native complexity.

- `acquire_memo_category(category, scope, policy)` returns credential-safe
  statement, quote, Peer Set or TTM evidence under saved request limits. The
  result has the requested category's own type.
- `can_reuse_memo_category` checks category-specific request compatibility;
  freshness and owned selection belong to the application synchronizer.
- Interpretation methods accept durable Provider Payloads and return
  provider-neutral Standardized Fact drafts without persistence.

The provider catalog is the authoritative home for provider-native vocabulary:
dataset names, endpoint paths, source-key maps, aliases, and the provider's
payload-set policy. Generic processing must not acquire knowledge of those
names.

An interpretation module owns dataset completeness, row selection, validation,
unit conversion, and mapping metadata for its capability. It must preserve the
Provider Payload id and provider-native dataset/source details necessary to
trace each Standardized Fact back to Bronze evidence. It must fail hard with a
structured error when required identity, selection, or lineage is missing.

FMP acquisition timestamps each received response. Financial interpretation
retains `reportedCurrency`, known annual or point-in-time basis, and an explicit
`startDate` through the reporting period end when supplied. It does not infer
duration from a quarter label. Monetary amounts and share counts retain their
source scale, actual zeroes, and signs; diluted weighted-average shares remain
distinct from the existing share metric. Reused drafts retain both local Bronze
lineage and the original source identity and observation time.

### FMP quarterly income evidence

Checked on 2026-10-18: the [stable income endpoint](https://site.financialmodelingprep.com/developer/docs/stable/income-statement)
lists quarterly requests but shows an FY AAPL response without a start date. The
abridged [offline example](../../../../tests/fixtures/fmp_income_duration.json)
retains its provenance and the other reviewed sources. The
[parsing methodology](https://site.financialmodelingprep.com/developer/docs/parsing-statements)
does not specify discrete-quarter versus cumulative-YTD selection. The
[official income example repository](https://github.com/FinancialModelingPrep/income-statement-api)
also pairs a quarterly request with an FY response example.

An [illustrative factor-model article](https://site.financialmodelingprep.com/insights/data/screening-models/how-to-construct-transparent-value-momentum-and-quality-factors-from)
sums four quarterly income records, which suggests discrete-quarter usage. It
does not supply a representative quarterly raw response or a duration guarantee.
The reviewed evidence therefore does not establish a quarterly income convention
that this facade accepts. This is an evidence limitation, not a claim that FMP
has no quarterly coverage. No authenticated provider calls were made.

#### Quarterly interpretation limits

Quarterly income basis stays unknown. Supplied `startDate` and reporting end are
retained without classifying the interval or inventing dates. Same-quarter
year-over-year growth and margin changes retain `unknown_period_basis`
exclusions, even with supplied endpoints; same-statement margins and income per
diluted share remain available. Facade-to-analysis regressions use clearly
synthetic quarter variations of the annual example. Accepting a convention
requires representative quarterly provider evidence reconciled to its duration
or an explicit endpoint guarantee; put that mapping in the FMP facade.

### FMP cash-flow evidence

The [stable cash-flow endpoint example](https://site.financialmodelingprep.com/developer/docs/stable/cashflow-statement)
was checked on 2026-10-18. Its annual AAPL row reports OCF of 111,482 million USD,
capex of −12,715 million USD and FCF of 98,767 million USD. The abridged offline
[fixture](../../../../tests/fixtures/fmp_cash_flow_sign.json) records those fields
and provenance. FMP interpretation preserves the raw signs and annotates
`capital_expenditure_sign: outflow_negative` and its definition source in mapping
metadata. Pure calculations consume this neutral convention without checking
provider identity.

#### Quarterly cash-flow limits

The annual example and endpoint description do **not** establish whether Q2/Q3
cash flows are discrete quarters or cumulative YTD. No quarterly cash-flow
convention is accepted from those sources. Quarter-only FMP facts retain unknown
basis and duration, and cash-flow calculations return explicit exclusions.
Even a supplied `startDate` is retained without inferring an unverified basis.
A facade regression uses a clearly synthetic Q2 label variation to ensure the
annual sign evidence never becomes quarterly duration evidence. Future support
requires representative source evidence, not a quarter-label assumption.

### FMP statement history

#### Acquire annual and quarterly history

`FMPAcquisition.acquire_statement_history(scope)` in
[`acquisition.py`](fmp/acquisition.py) requests income, balance-sheet, and
cash-flow statements separately for `annual` and `quarter` periods. Annual
request coverage equals `annual_observations`, which defaults to five. Its
`quarterly_limit` defaults to 24. Memo acquisition instead passes the job's saved
[`FinancialAcquisitionPolicy`](../../domain/financial_acquisitions.py), whose
defaults request five annual rows and five quarterly rows per statement.
Callers can explicitly request greater coverage; these defaults are not a hard cap.
Changing defaults does not rewrite a job's saved policy values.

Annual requests include no surplus for duplicate reporting periods. Five returned
rows can therefore yield fewer than five distinct annual observations. Short
quarterly history can also leave prior-year comparisons unavailable.

Durable request metadata includes symbol, period, and limit.
`can_reuse_statement_history` requires all six request identities with at least
the requested coverage, so legacy responses with implicit annual coverage cannot
satisfy it. Additional response-filtering request keys cannot satisfy the
unfiltered history policy. This checks request compatibility; freshness remains
the caller's responsibility.

#### Select observations

`interpret_statement_history` accepts these six durable payloads for one symbol
and ResearchJob, including empty successful responses. It selects up to five
annual observations per statement from reporting dates, then quarters newer than
the latest available annual and their prior-fiscal-year counterparts. Without
an annual baseline it retains available quarters. Duplicate fiscal periods use
the latest filing date, then period end; an exact tie retains the first source
position. Selection preserves original Bronze indexes, units and observation
times. Quarterly flow durations remain unknown without explicit source evidence.
See [statement history selection](fmp/statement_history.py) for the provider policy.

#### Interpret callable memo inputs

`interpret_memo_statements` shares the history selection rules but accepts
available explicit annual or quarterly requests. It validates actual request
identities without requiring the other cadence or every supplemental response;
provider-neutral memo validation requires one matching three-statement period.
Optional legacy key metrics are ignored. Memo selection anchors interim quarters
to the latest annual period shared by all three statement types; without such a
baseline it keeps available quarterly history. Newer incomplete annuals remain
visible with calculation gaps and cannot discard the matching quarterly input.
The strict six-response `interpret_statement_history` contract retains its
latest-available-annual selection policy.

### FMP quotes

`interpret_quote` accepts a required positive finite quote. A retained profile
can supply currency without supplying beta; a quote-only response retains unknown
currency when the quote omits it. Quote mapping metadata preserves
source observation time, original Bronze identity and selected row indexes.

Memo preparation uses these interpretation seams with its exact selected Bronze
identities. Acquisition requests statement history, quotes, Peer Sets and optional
Key Metrics TTM. When interpreting historical evidence, a stored profile can still
supply quote currency; stored non-TTM key metrics are ignored by memo interpretation.

### FMP memo acquisition and reuse

`acquire_memo_category` acquires one statement-history, quote, Peer Set or TTM
category. It bypasses HTTP caches, including a warm cached-client entry, before
returning evidence for a new upstream check. `can_reuse_memo_category` owns
dataset, symbol and full
request-policy compatibility, including explicit annual/quarterly history and
sufficient coverage. Optional TTM request failures are not reusable coverage.
`validate_memo_payloads` interprets newly persisted statement and quote rows
before their caller selects them, so malformed required evidence rolls back.

#### Request budgets and failures

The memo path uses the saved policy's retry count for each HTTP request. A shared
[`ProviderRequestBudget`](request_budget.py) limits actual attempts and concurrent
HTTP calls across categories, including the six statement endpoints and TTM
retries. Exhausted Peer Set HTTP/transport failures return safe typed outcomes;
malformed evidence, budget exhaustion and cancellation propagate. Standalone
statement-history, Peer Set and TTM acquisition retain their default three-attempt
policy. `interpret_memo_statements` accepts
the saved annual observation count while retaining its shared-period selection
rules.

#### Reporting and filing metadata

`memo_reporting_periods` and `memo_latest_filing_at` expose only explicit source
metadata; response observation time cannot create a reporting period or captured
filing. Filing dates have day precision; naive datetime values without a known
timezone are not promoted into exact availability timestamps. Application-owned
category checks compare returned content and reporting periods independently of
request times. See the [category acquisition contract](../../../../docs/data-engineering-pipelines.md#operational-rules)
for policy, pinning, cloning and transaction boundaries.

### FMP Peer Sets

`FMPAcquisition.acquire_peer_set(subject_symbol)` and
`FMPProvider.interpret_peer_set(payload)` acquire and interpret a Peer Set. These
use the stable Stock Peers endpoint and the provider-neutral
[peer contracts](../../domain/financial_payloads.py). Acquisition preserves every
provider field; interpretation normalizes request symbols in provider order
and explains duplicate and subject exclusions by source row. A successful empty
array is an empty Peer Set. Malformed rows and provider error objects raise
instead of becoming absent coverage. Provider membership does not establish
economic comparability. Financial acquisition selects the job's Bronze Peer Set.
Preparation interprets its membership to schedule TTM requests.



### FMP TTM acquisition

`acquire_ttm(symbol=...)` in [`ttm.py`](fmp/ttm.py) separately acquires
optional Key Metrics TTM evidence for either the subject or a peer. It preserves
the full response, canonical requested company and observation time in a
provider-neutral [`RawTtmSnapshot`](../../domain/financial_payloads.py). Empty coverage and HTTP/transport
failure have different outcomes. Transient request failures retry at most three
times with a 30-second timeout per request. Diagnostics retain safe categories
and HTTP status rather than exception text or authenticated URLs. Malformed
responses and mismatched company identities raise integrity errors. This
capability remains optional for memo preparation.

### FMP TTM interpretation

`FMPProvider.interpret_ttm(durable_snapshot)` interprets each source row or
explicit acquisition gap without persistence. The versioned
[`ttm_catalog.py`](fmp/ttm_catalog.py) maps all 42 numeric fields from the approved
Key Metrics TTM sample to neutral metrics, units, definition provenance and
comparison rules. The recorded offline sample is
[`fmp_key_metrics_ttm.json`](../../../../tests/fixtures/fmp_key_metrics_ttm.json).
It includes the provider's `researchAndDevelopementToRevenueTTM` spelling.

Each interpreted measure's source field and its snapshot's original row index
resolve directly to the unchanged Bronze response. New fields are unsupported
until cataloged. Missing, boolean, nonnumeric and nonfinite values have distinct
reasons. Real zeroes and negative values are retained; only positive valuation
multiples qualify as median candidates. No values are locally reconstructed.

The catalog links FMP's endpoint sample, financial formulas, or FAQ and discloses
where an exact derivation is unspecified or the published methodology is ambiguous.
Observation time is not a reporting date. Currency stays unknown unless supplied
explicitly by the response; no ticker-based currency inference is performed.

## SEC EDGAR acquisition

SEC EDGAR acquisition returns raw documents for shared Document-layer evidence
rather than job-owned Provider Payloads. It resolves canonical
`(CIK, accession number, document name)` identities under the Filing Selection
Policy, then retrieves the bytes the
[document ingestion service](../../services/documents/sec_edgar/ingestion.py)
lacks. That service reuses verified held documents; object storage is
write-if-absent, and a checksum or content-length conflict for an existing
identity is an explicit failure rather than an overwrite.

Every SEC request sends the `SEC_USER_AGENT` setting as its User-Agent, as
SEC fair-access rules require an application name and a contact email.
[`SecEdgarHttpClient`](sec_edgar/http_client.py) raises
`SecUserAgentNotConfiguredError` when the setting is missing, so no request
is sent without a real contact.

Each SEC request is tried up to six times for 429, 502, 503 and 504
responses and for network, protocol and timeout errors, with backoff of 1, 2,
4, 8 and 8 seconds plus jitter. No new attempt starts more than 30 seconds
after the first, so slow timeouts can't hold one URL for minutes. A
Retry-After longer than 10 seconds stops the retries at once. When `_request`
gives up, it reports why: retries exhausted, rate-limited beyond the maximum
wait, or a status that is not retried. Only exhausted retries on a filing
document become `FilingDocumentUnavailableError`, with the document identity
and reason. The processing service decides whether to skip that document or
fail the job. Every other failure, including any failed ticker or submissions
request, keeps its original HTTP or network error.

The SEC submissions payload is validated in `sec_edgar/catalog.py`; its
`isXBRL` and `isInlineXBRL` flags are normalized to 0 or 1 when filing metadata
is parsed. Tests include the numeric values returned by SEC.

`POST /sec-filings/ingest` calls `ingest_filings` and returns the effective
selection policy with durable document identities.

When a Filing Selection Policy has an `as_of` boundary, SEC EDGAR evaluates it
against the submission's SEC acceptance timestamp (the public-availability
time), not the report or filing date. A policy with `latest_per_form` then
keeps only that many filings of each listed form. It chooses them with the
shared latest-filing order in
[`sec_filings.py`](../../domain/sec_filings.py), which the Pinned
Retrieval Scope and processing also use: newest acceptance time in UTC first,
then ascending CIK, accession number and document name. The selected
identities are the immutable Selected Filing Set for the processing job.
Saved policies without the field, and the standalone endpoints, select every
matching filing in the submissions `recent` block.

## Adding a provider

1. Add its durable identity and configuration only where the system's existing
   identity/configuration interfaces require them.
2. Create `<provider>/` with a small public façade and keep its implementation
   private to that package.
3. Register the façade in `ProviderResolver` for both acquisition and durable
   payload interpretation.
4. Define only the provider-native datasets and capabilities it actually
   supports. If it introduces a new Provider Payload domain, first make the
   shared domain vocabulary, persistence model, and financial preparation workflow
   support that domain; do not mislabel sentiment as an existing domain.
5. Test through the façade for acquisition, reuse, and each supported
   capability. Verify that published financial evidence retains lineage to its
   selected provider sources.

Keep provider-specific tests beside adapter tests and test the public façade;
use internal modules directly only to protect a genuinely reusable internal
seam. This preserves a small caller interface while allowing the provider
package to evolve independently.
