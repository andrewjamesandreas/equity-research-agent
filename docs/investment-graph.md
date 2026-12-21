# Investment graph retirement

The investment graph, Value Analyst, Portfolio Manager, graph state and output
contracts, prompts, DCF, WACC and forward cash-flow projection calculations have
been retired. ResearchJobs execute the
[financial memo lifecycle](user-flow.md#5-follow-the-analysis-lifecycle).
Unfinished legacy jobs receive an explicit unsupported-workflow error.

Historical decision and Reasoning Trace API reads have been removed. The graph
tables and their stored records have also been dropped; see
[dropped graph storage](#dropped-graph-storage).

SEC question execution and memo writing own their durable attempts, claims and
publication boundaries. The worker selects memo evidence from the saved
Complete Assessment Set and financial outcome. A validated memo and ResearchJob
completion commit together. See [agent runtime](investment-agents.md) and
[data-engineering pipelines](data-engineering-pipelines.md).

Memo preparation uses detached
[Standardized Facts](standardized-facts.md#access-for-memo-preparation)
and pure [historical financial analysis](../src/app/domain/financial_analysis/README.md).

## Retained storage and workflow identities

These legacy structures were kept when graph execution was retired. They remain in the schema.

| Retained surface | Purpose and boundary |
| --- | --- |
| `research_job.graph_started_at` | Historical start marker; active execution never gates recovery on it |
| `legacy_graph/v1` | Immutable historical workflow identity; unfinished jobs are rejected explicitly |
| `silver_key_metrics`, `silver_economic`, `manifest` | Retained legacy facts and per-call request metadata |
| Provider domains and FMP dataset enum values | Original raw evidence identities, including retired endpoint names |

The API pins `financial_memo/v2` when accepting a new submission, and direct ORM
creation defaults to it. Raw SQL inserts retain the `financial_memo/v1` server
default, which workers refuse.
Revision
[`e7f9a1b3c5d0`](../alembic/versions/e7f9a1b3c5d0_default_new_jobs_to_financial_memo.py)
changed the database insert default and retained original pins.
Downgrade restores the prior insert default.

Shared ResearchJobs, SEC documents/assessments, financial acquisitions,
Financial Analysis Sets, memo records, and TTM evidence remain active.
Historical Silver statement and quote rows, including `silver_market_data`,
remain in storage. A later cleanup of the structures above must audit foreign
keys, relationships, retained payloads and consumers first. It cannot infer
ownership from a broad package name or delete a shared parent record.

## Dropped graph storage

The owner approved dropping the graph tables and their data on 17 December 2026.
Revision
[`270e464519b5`](../alembic/versions/270e464519b5_drop_retired_investment_graph_tables.py)
drops these ten tables, children first:

| Dropped tables | Former content |
| --- | --- |
| `gold_agent_runs`, `gold_model_transcript_entries` | Completed graph invocations and messages |
| `gold_valuation_versions`, `gold_review_rounds`, `gold_critiques`, `gold_critique_responses` | Analyst submissions and review relationships |
| `gold_investment_decisions`, `gold_agents`, `gold_economic_snapshots`, `gold_market_snapshots` | Decisions and their agent/economic/market dimensions |

Their ORM models, `ResearchJob` relationships and repositories were removed in
the same change. Earlier revisions still create the tables, so the migration
chain replays from an empty database. Downgrading the drop recreates the empty
tables with their original columns, indexes and constraints. It cannot restore
the dropped records.
