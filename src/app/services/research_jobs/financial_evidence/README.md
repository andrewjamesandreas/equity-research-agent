# Financial evidence

This stage gets a ResearchJob's financial data from Financial Modeling Prep
(FMP): the company's statements, its quote, its peers, and trailing
twelve-month (TTM) figures. It publishes a
[Financial Analysis Set](../../../../../GLOSSARY.md), or saves the reason
financial data is unavailable. It exists so every figure in the memo comes
from one saved set that a resumed memo reads again unchanged. Financial data
is optional: without it, the memo is written from filings alone.

## Where it fits

```text
ResearchJob -> financial_evidence, alongside sec_evidence -> research_memo
```

- Takes: the job's ticker.
- Produces: a `FinancialAnalysisSet`, or a `FinancialUnavailable` with its
  reason.
- Called by: `run_full_pipeline` in [pipeline.py](../pipeline.py).
- Entry point:
  `preparation.prepare_financial_evidence(job_id, user_id, *, session_factory)`.
  Calling it again is safe: it returns the job's saved outcome.
- The [ResearchJob guide](../README.md#a-jobs-life) shows the whole pipeline.

## How it works

1. [preparation.py](preparation.py) returns the saved outcome if the job
   already has one.
2. It pins the acquisition policy: it saves the default
   `FinancialAcquisitionPolicy` with the job, or reads the saved one. The
   policy sets request limits, freshness windows, and a deadline of 120
   seconds by default.
3. It takes a per-job Redis lock, so only one worker gets data for the job.
4. It gets the statements, then the quote. If the statements share no
   reporting period, it saves `missing_coverage`.
5. It gets the Peer Set (the companies the memo compares against), then TTM
   figures for the company and each peer.
6. It builds the Financial Analysis Set from the saved data alone and
   publishes it in one transaction.

### Reuse and freshness

For each data category, [acquisition_sync.py](acquisition_sync.py) either
reuses data another job fetched within the category's freshness window, or
fetches new data. It then saves a selection: the job's record of which saved
data it uses. Every new job fetches its own quote.

## What it saves

| Table | Repository | Holds |
| --- | --- | --- |
| `financial_acquisitions` | [`FinancialAcquisitionRepository`](../../../../database/crud/financial/acquisitions.py) | The pinned policy and the Peer Set outcome |
| `financial_payload_selections`, `financial_ttm_selections` | [`FinancialAcquisitionRepository`](../../../../database/crud/financial/acquisitions.py) | Which saved data the job uses |
| `bronze_provider_payloads`, `bronze_peer_sets`, `bronze_ttm_snapshots` | [`FinancialAcquisitionReuseRepository`](../../../../database/crud/financial/acquisition_reuse.py) | Raw FMP responses, reusable by other jobs |
| `gold_financial_analysis_sets` | [`FinancialAnalysisSetRepository`](../../../../database/crud/financial/analysis_sets.py) | The published set |
| `financial_unavailability` | [`FinancialAvailabilityRepository`](../../../../database/crud/financial/availability.py) | Why no set was published |

## When it fails

Missing data doesn't fail the job. The stage saves
`financial_unavailability.reason`, and the job continues without financial
data. [`FinancialUnavailableReason`](../../../domain/financial_acquisitions.py)
lists the reasons: missing coverage, FMP credential, subscription, access,
rate-limit, service, or transport failures, and `provider_deadline` when the
deadline expires during an FMP request.

Any other error fails the job with `failure_cause` `preparation_failed`. This
covers database and lock timeouts, an exhausted request budget, and integrity
errors such as mixed-provider data. The worker log shows
`ResearchJob <id> preparation failed` with the traceback.

## Common changes

| Change | Where |
| --- | --- |
| Request limits, history length, freshness windows, or the deadline | Defaults in [`FinancialAcquisitionPolicy`](../../../domain/financial_acquisitions.py). New jobs only: each job keeps its pinned policy. |
| Acquisition order, required inputs, TTM companies, or how saved data becomes a set | `FinancialPreparationService`, `ttm_company_symbols`, and `publish_or_recover_analysis_set` in [preparation.py](preparation.py) |
| Reuse rules for one category | `CATEGORY_RULES` in [acquisition_sync.py](acquisition_sync.py) |
| FMP requests or field meanings | [Provider adapter guide](../../../external_apis/adapters/README.md) |
| Formulas or peer eligibility | [Financial analysis guide](../../../domain/financial_analysis/README.md) |

To add a data category, for new jobs only:

1. Add it to `FinancialAcquisitionCategory`, with its result types, and add
   a freshness field to `FinancialAcquisitionPolicy`.
2. Add a `CATEGORY_RULES` entry in [acquisition_sync.py](acquisition_sync.py)
   and a call in `FinancialPreparationService._acquire`.
3. Add it to the `category IN (...)` check constraints in
   `src/database/financial/` (`unavailability.py`, `acquisition_checks.py`,
   and `acquisitions.py` if it is a payload), with an Alembic migration.
4. Handle it in the FMP adapter. `just typecheck` finds the `match`
   statements in [fmp.py](../../../external_apis/adapters/fmp/fmp.py), but
   not the steps above.

The [acquisition rules](../../../../../docs/data-engineering-pipelines.md#operational-rules)
explain freshness and request limits in more depth.

## Files

| Module | What it does | Public |
| --- | --- | --- |
| [preparation.py](preparation.py) | Entry point. Pins the policy, takes the lock, orders acquisition, and publishes the set or saves why it's unavailable. | Yes |
| [acquisition_sync.py](acquisition_sync.py) | Reuses or fetches one category of data and saves the job's selection. | No |

The main tests:

```text
tests/
├── services/
│   ├── test_financial_preparation.py
│   └── test_financial_acquisition_reuse.py
└── database/
    └── test_financial_analysis_sets.py
```

Run them from the repository root. They stub FMP and need Docker:

```bash
uv run pytest -q tests/services/test_financial_preparation.py tests/services/test_financial_acquisition_reuse.py tests/database/test_financial_analysis_sets.py
```

## Rules to keep

- Each job has one final outcome, and a repeated call returns it. The memo
  then always sees the same figures.
- The Redis lock lasts the policy's deadline plus 30 seconds. The extra time
  lets the final write finish after an FMP deadline.
- Publication reads only saved data and never calls FMP. A recovered set
  then matches the original.
- TTM requests are exactly the company, then each peer. Publication rejects
  any other set, so no figure goes missing silently.
- A failed peer or TTM request stays distinct from an empty response. The
  memo then reports the right gap.
