# Reviewed financial Research Memo example

This synthetic example checks numerical interpretation and evidence gaps for the
memo-final workflow. Its figures describe no real company. The deterministic
provider responses and writer are in the
[cross-boundary acceptance tests](../tests/services/test_financial_memo_acceptance.py).
The tests submit through the API, execute the real preparation and publication
services, exercise owned writer tools, and retrieve the saved cited memo using a
Bearer JWT. No live provider or model is required.

## Annual example

All statement amounts below are synthetic USD amounts, rather than millions.
The provider supplies two annual observations, FY2024 and FY2025. The current
quote is a separate observation of 123; it is not a fiscal-year-end price.

| Reported financial input | FY2024 | FY2025 |
| --- | ---: | ---: |
| Revenue | 100 | 120 |
| Operating income | 10 | 18 |
| Net income | 8 | 12 |
| Diluted weighted-average shares | 10 | 12 |
| Operating cash flow | 12 | 16 |
| Signed capital expenditure | -4 | -5 |
| Reported free cash flow | 8 | 11 |

The reviewed arithmetic is revenue growth of 20% (`120 / 100 - 1`), operating
margin rising from 10% to 15% (5 percentage points), and net income per diluted
share rising from 0.80 to 1.00 (25%). Net income grew 50%, but share dilution means
per-share earnings grew more slowly. The FY2025 FCF reconciliation is
`16 + (-5) = 11`; the signed outflow remains negative. Two annual observations
provide one annual growth interval, not a five-year CAGR.

Provider-supplied peer ROE values of 20%, 30% and 50% have an unweighted median of
30%. The subject's 40% is excluded from that median. Duplicate peer membership and
subject self-membership do not add observations. The full saved comparison keeps
individual values, definitions, source times, exclusions and all supported
metrics, including metrics without sufficient data for a median. Neither ROE nor
provider membership alone establishes a valuation premium or economic comparability.

## Interpretation review

| Claim type | Permitted interpretation | Evidence and limit |
| --- | --- | --- |
| Reported Fact | The synthetic filing discusses revenue growth, products and customers. | Cite the owned SEC passage. Its text does not quantify the provider's financial growth or establish its cause. |
| Provider-supplied financial observation | FY2025 revenue is USD 120 and the current quote is 123. | Cite statement and quote Financial Evidence References. Provider-derived periods do not prove a verified link to that SEC filing. |
| Calculation | Revenue grew 20%; operating margin increased 5 percentage points. | Cite the saved calculation with its versioned formula and contributing periods and figures. A fraction of 0.20 displays as 20%, not 0.20%. |
| Management Explanation | No management explanation of the 20% increase is supplied. | Do not turn a mention of customers into an attributed claim that price, volume or customer retention caused growth. If a filing supplied such an explanation, attribute it to management and assess it against the figures. |
| Analytical Inference | Revenue growth alone does not establish durable pricing power. | The numerical basis is known; pricing, mix and volume evidence is missing. More volume at unchanged prices could produce the same growth. |

The acceptance memo cites the statement, growth calculation, quote, eligible
peer median and SEC passage. The additional arithmetic above is reviewed directly
against the supplied inputs; it is not a claim that a fake model independently
discovered or validated those conclusions. Structural and citation checks prove
saved-reference integrity, not semantic reliability of a live model.

## Quarterly-only example and explicit gaps

The second acceptance case supplies only Q1 2026 statements, one supported 10-Q,
one peer and an empty successful subject TTM response. The job still completes,
and the saved memo states:

- Annual financial history and annual SEC evidence are unavailable. Questions
  restricted to 10-K evidence remain insufficient-evidence assessments.
- Subject TTM coverage is unavailable. No quarter is annualized and no TTM is
  reconstructed; no subject premium or discount can be asserted.
- One eligible peer does not meet the three-observation threshold for a median.
- Unknown quarterly cash-flow duration prevents comparable cash-flow calculations.

An empty successful TTM response means `coverage_unavailable`. An exhausted
request means `request_failed` and retains its operational reason; these are
different saved gaps. The
[pipeline failure and recovery tests](../tests/services/test_financial_memo_pipeline.py)
also cover optional request failures, required financial and SEC failures,
exhausted writer failure, cancellation and concurrent redelivery.

Run the two examples with:

```bash
uv run pytest -q tests/services/test_financial_memo_acceptance.py
```

The tests use disposable Testcontainers PostgreSQL; Docker must be running. Use
the [Justfile](../Justfile) recipes `just quality` and `just test` for final
repository validation.
