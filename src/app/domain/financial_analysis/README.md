# Financial analysis

This package contains pure, deterministic historical financial calculations for
memo preparation: income, cash-flow and liquidity analysis, plus peer TTM
comparisons. It does not fetch data, access the database, manage ResearchJobs
or make investment decisions.

The package consumes detached Standardized Facts and produces versioned traced
results. Provider interpretation owns source meaning and units; financial
preparation and publication own evidence selection and persistence.

## Historical income analysis

[`income.py`](income.py) consumes detached statement facts without database or
provider access. Call `analyze_income_history(inputs.financial_drafts)` with
`MemoFactInputs` to produce revenue and earnings growth, annual revenue CAGR,
operating/net margins and their changes, diluted-share changes, and income per
diluted weighted-average share and its changes. Financial preparation and
publication compose these calculations for the memo.

### Result units and lineage

Each [`CalculationResult`](results.py) identifies its versioned formula, unit,
optional currency, exact scalar input values and periods, and copied Bronze
mapping metadata. Excluded calculations retain their inputs and explicit reasons.
Ratios and growth use fractions (`0.1` means 10%); margin changes use percentage
points. Monetary changes preserve the reporting currency.

The [display unit rule](display_units.py) supplies the scale for chart axes and
cited values. For example, the saved current ratio of `2` displays as `2×`.

### Period and calculation eligibility

Comparisons use the same fiscal label in consecutive years, compatible currencies
and units, and known compatible duration semantics. Annual facts can rely on an
explicit annual basis when both duration endpoints are absent. Discrete-quarter
basis also establishes duration; year-to-date comparisons require explicit
intervals. Supplied intervals must be complete and comparable; quarter labels
alone do not establish a duration. A 7-day difference permits 52/53-week fiscal
calendars; annual reporting ends must remain 350–380 days apart. Unknown basis or
duration produces an exclusion rather than an invented period.

| Calculation | Eligibility or limit |
| --- | --- |
| Percentage growth | Prior value must be positive. Otherwise, the absolute change remains available. |
| Annual revenue CAGR | Require usable continuous annual history and positive endpoints. Label elapsed intervals: five observations span four intervals. |
| Operating and net margins | Revenue must be positive. |
| Per-share income and dilution | Diluted weighted-average shares must be positive. |

Missing values remain distinct from reported zeroes. Point-in-time shares
outstanding are never substituted for diluted weighted-average shares.

Duplicate selected income periods and mixed-company income histories are rejected
as ambiguous input. Other statement kinds are ignored by this entry point.

## Cash-flow and liquidity analysis

[`cash_flow.py`](cash_flow.py) consumes the same detached financial drafts through
`analyze_cash_flow_history`. It returns cash conversion, FCF reconciliation and
its discrepancy from reported FCF, capital spending, FCF per diluted
weighted-average share, current ratio, and debt/cash changes. Results use the
same traced `CalculationResult` contract as income analysis. Reported FCF, signed
capex, debt and cash remain visible in the exact scalar inputs even when a
calculation is excluded. Balance changes compare consecutive annual or the same
quarter in consecutive fiscal years; point-in-time balances are validated
separately from flow durations.

### Eligibility and exclusions

| Calculation | Required evidence |
| --- | --- |
| Cash conversion | Positive net income and matching known earnings and cash-flow durations |
| FCF per share | Compatible positive diluted weighted-average shares; point-in-time shares are never substituted |
| Current ratio | Same-instant current assets and positive current liabilities |

Missing values, unknown units/currencies, incompatible currencies, and unknown
or mismatched flow durations retain explicit exclusions. Annual, discrete-quarter
and cumulative YTD basis and intervals remain attached to inputs; no local TTM
is reconstructed.

### Signed capital expenditure and FCF

Reconciliation adds OCF to signed capex only when provider interpretation supplies
neutral `capital_expenditure_sign: outflow_negative` mapping metadata. It returns
reported FCF minus that reconciliation separately, preserving the reported value.
The positive spending display negates nonpositive capex; positive signed inflows
are excluded from that display. Unannotated historical facts have an explicit
unknown-sign gap. The [provider guide](../../external_apis/adapters/README.md#fmp-cash-flow-evidence)
owns FMP evidence and the unresolved quarterly duration convention.

### Reported capital-return context

`retain_capital_return_context` copies supplied TTM ROIC/ROCE measures with their
original definition, source field, observation time, Bronze snapshot and row,
including unavailable outcomes. These are reported context, with no local
return-on-capital model or invented reporting dates.

## Peer TTM comparisons

Call [`compare_peer_ttm`](peers.py) with a detached `SavedPeerSet` and selected
`SavedTtmFactSnapshot` objects from the same ResearchJob. It returns every
supported neutral TTM metric, the subject observation, distinct peer observations,
and a versioned unweighted median when at least three peers qualify. An even count
uses the mean of the two middle values. Source snapshots retain original times,
Bronze and Silver identities, definitions, unavailable outcomes and unsupported
fields. Missing subject TTM still permits peer context; no subject premium,
discount or target price is calculated.

### Peer eligibility

Eligibility is independent for each metric:

| Concern | Rule |
| --- | --- |
| Definitions, catalogue version, and units | Use known subject metadata as the anchor. Otherwise, eligible peers must agree. Conflicts produce explicit exclusions. |
| Monetary and per-share values | Require known compatible currency. Use known subject currency, or require one currency across eligible peers. |
| Unknown currency | Do not infer or convert it. |

These checks do not choose an arbitrary reference group when metadata conflicts.

### Retained results and integrity checks

[`PeerComparisonSet`](peer_results.py) retains individual values, included and
excluded symbols, reasons and valid counts. Valuation multiples require positive
values; meaningful signed yields, returns, working capital and cycle durations
remain eligible. No outliers are trimmed. Size, per-share denomination and
business economics remain interpretation limits, with no universal quality rank.
Duplicate selected snapshots or metrics, cross-job evidence and malformed
membership raise `ValueError`; duplicate membership symbols and the subject are
removed before counting peers. This pure callable does not activate submissions.

## When changing calculations

Keep functions deterministic and free of infrastructure dependencies. Preserve
explicit exclusions for missing or incompatible evidence, source lineage, and
the validation rules documented above. Add or update the focused tests under
`tests/tools/financial_analysis/` for any changed formula or boundary.
