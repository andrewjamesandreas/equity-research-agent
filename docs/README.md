# Architecture guide

This guide explains how the system is put together and where each part lives.
Read the overview to understand the shape of the system, then use
[Start here](#start-here) to find the guide for a specific change. The root
[README](../README.md) covers what the system does and how to run it.

## System overview

A FastAPI service accepts a ticker and queues a ResearchJob. A Taskiq worker
runs the job: it prepares SEC evidence and financial data, has a model answer
each research question from cited passages, and writes the memo. PostgreSQL
with pgvector stores every input, intermediate result and memo; Redis carries
the queue; object storage holds raw filings; and a LiteLLM gateway fronts the
model providers. A React site lets invited users request and read memos.

Dependencies point down. Each layer imports only the layers below it, and
import-linter enforces this on every change; see
[package dependency direction](database-design.md#package-dependency-direction).

```mermaid
flowchart TD
    Delivery["Delivery: api, cli"] --> Queue["task_queue"]
    Queue --> Services["services: research_jobs, documents"]
    Delivery --> Services
    Services --> Edge["agents, external_apis"]
    Services --> DB["database: models and repositories"]
    Edge --> Domain["config, domain"]
    DB --> Domain
    Eval["evaluation (never imported by the app)"] -.-> Services
```

| Component | Code | Owns | Guide |
| --- | --- | --- | --- |
| API and CLI | `src/app/api`, `src/app/cli` | HTTP endpoints, authentication and local helpers | [API](api.md) |
| ResearchJob pipeline | `src/app/services/research_jobs` | The stages from a submitted ticker to a saved memo | [ResearchJob services](../src/app/services/research_jobs/README.md) |
| Document services | `src/app/services/documents` | Storing, parsing, chunking and embedding SEC filings | [Document services](../src/app/services/documents/README.md) |
| Agents | `src/app/agents` | Model settings, prompts and the request path to providers | [Agent runtime](investment-agents.md) |
| Provider adapters | `src/app/external_apis/adapters` | SEC EDGAR and Financial Modeling Prep clients | [Adapters](../src/app/external_apis/adapters/README.md) |
| Domain | `src/app/domain` | Provider-neutral facts and the financial calculations | [Standardized Facts](standardized-facts.md) |
| Database | `src/database` | Table models and repositories; repositories stage changes and callers commit | [Database design](database-design.md) |
| Evaluation | `src/evaluation` | Measurement workflows that run beside the application | [Evaluation](../src/evaluation/README.md) |
| Frontend | `frontend` | The invited-user website | [Frontend](../frontend/README.md) |

## Start here

Find the change you want to make, then read its guide.

| If you need to… | Read | Then go deeper |
| --- | --- | --- |
| Add tests, change fixtures, or profile test performance | [Test design and fixture performance](../tests/README.md) | Shared fixtures in `tests/conftest.py`; test commands in the root README and Justfile |
| Change an agent's model, prompt, tool, capability, or structured output | [Agent runtime](investment-agents.md) | [Question assessment](../src/app/services/research_jobs/question_assessment/README.md) and [memo writer](../src/app/services/research_jobs/research_memo/README.md) |
| Build the invited-user website | [Frontend application](../frontend/README.md) | [Frontend design](frontend-design.md) and [API](api.md) |
| Change an HTTP endpoint, authentication, or response contract | [API](api.md) | [end-to-end user flow](user-flow.md) and `src/app/api/` |
| Understand the user-visible lifecycle of an analysis | [End-to-end user flow](user-flow.md) | [API](api.md) and the [ResearchJob code map](../src/app/services/research_jobs/README.md) |
| Submit through the CLI, view local responses, or provision a trial account | [Local API and account helpers](../src/app/cli/README.md) | [API](api.md) and [runtime setup](runtime-configuration.md#local-setup-prerequisites) |
| Change ingestion, normalisation, or provider integration | [Data-engineering pipelines](data-engineering-pipelines.md) | [adapter guide](../src/app/external_apis/adapters/README.md) and [financial evidence guide](../src/app/services/research_jobs/financial_evidence/README.md) |
| Change financial acquisition, reuse, preparation, or publication | [Financial evidence](../src/app/services/research_jobs/financial_evidence/README.md#common-changes) | [Standardized Facts](standardized-facts.md) and [selection integrity](database-design.md#key-ownership-and-integrity-rules) |
| Add or change a provider-neutral metric, fact, or lineage rule | [Standardized Facts](standardized-facts.md) | [data-engineering pipelines](data-engineering-pipelines.md), `src/app/domain/standardized_facts/`, and `src/app/services/research_jobs/financial_evidence/` |
| Change historical income, cash-flow or peer calculations | [Financial analysis](../src/app/domain/financial_analysis/README.md) | `src/app/domain/financial_analysis/` and `tests/tools/financial_analysis/` |
| Change SEC filing evidence, chunking, or retrieval | [Data-engineering pipelines](data-engineering-pipelines.md) | [Document services](../src/app/services/documents/README.md), `src/app/external_apis/adapters/sec_edgar/`, `src/app/services/documents/sec_edgar/`, and [SEC evidence](../src/app/services/research_jobs/sec_evidence/README.md) for ResearchJob retrieval |
| Change question assessment behavior, validation, limits, or persistence | [Question assessment service](../src/app/services/research_jobs/question_assessment/README.md#common-changes) | Use its [file table](../src/app/services/research_jobs/question_assessment/README.md#files) to reach the owning module or repository. |
| Consume a Complete Assessment Set and owned Cited Passages for memo synthesis | [How question assessment works](../src/app/services/research_jobs/question_assessment/README.md#how-it-works) | [`CompleteAssessmentSet`](../src/app/services/research_jobs/question_assessment/contracts.py) and [`QuestionAssessmentSetRepository`](../src/database/crud/question_assessment/question_assessment_sets.py): `get_for_research_job` and `get_cited_passage`. |
| Change research memo writing, durable execution, persistence, input loading, passage access, output fields, backlog ordering, or inline citation checks | [Research memo](../src/app/services/research_jobs/research_memo/README.md) | [Research memo design](research-memo-design.md); [pipeline lifecycle](user-flow.md#5-follow-the-analysis-lifecycle). |
| Change SEC extraction evaluation, automated review, or recovery | [SEC extraction quality](../src/evaluation/sec_extraction/README.md#run-a-check) | [Evaluation entry point](../src/evaluation/sec_extraction/run.py); `just sec-extraction-eval --live` measures and reviews in one command, and `--resume` finishes interrupted review. Dated scores are in its [score history](../src/evaluation/sec_extraction/evals.md). |
| Run SEC retrieval evaluation or interpret benchmark results | [SEC retrieval evaluation](../src/evaluation/sec_retrieval/README.md) | Use its configuration, scoring, and completed-run comparison sections; dated benchmark results are in its [score history](../src/evaluation/sec_retrieval/evals.md). |
| Evaluate the memo writer against a saved memo input or inspect an evaluation attempt | [Research memo evaluation](../src/evaluation/research_memo/README.md) | `just memo-writer-eval` runs offline preflight; `--live` sends one request. |
| Run or interpret chunking timing benchmarks | [Chunking time benchmarks](../src/evaluation/chunk_time_benchmarking/README.md) | Follow its benchmark module and recorded result links. |
| Change persistence, queries, or schema evolution | [Database design](database-design.md) | [Package layout](database-design.md#package-layout), `alembic/`, and database tests |
| Add an import between top-level packages or change the dependency rules | [Package dependency direction](database-design.md#package-dependency-direction) | The import-linter contracts in [`pyproject.toml`](../pyproject.toml); run `just imports-check`. |
| Configure, run, or troubleshoot the local runtime | [Runtime and configuration](runtime-configuration.md) | root README, `.env.example`, Compose, and `src/app/config/` |
| Look up the system's business vocabulary | [Domain glossary](../GLOSSARY.md) | `src/app/domain/` |

The [ResearchJob pipeline](../src/app/services/research_jobs/README.md#a-jobs-life) runs
SEC assessment and financial preparation concurrently. New API submissions pin
`financial_memo/v2` before dispatch. The bounded writer uses the saved evidence
that supports a memo. Validated publication completes the job atomically,
and successful `wait=true` returns the saved memo.

Evaluation guides own their fixtures, labels, reports, and measurement workflows
separately from production preparation and assessment.

The [reviewed financial memo example](financial-memo-reviewed-example.md) follows
synthetic statements, quote and peer values through preparation, cited writing
and authenticated API retrieval. It distinguishes numerical calculations from
interpretation and shows how quarterly-only coverage limits the final memo.

## Retained storage

The [storage compatibility inventory](investment-graph.md) owns the schema and
workflow identities kept from the retired investment graph. Use the capability
guides above for current behaviour.

## Documentation rules

For new documents, edits, and reviews, follow the
[documentation style guide](style-guide.md). It defines the repository's writing,
UK English, and formatting conventions.

The documentation follows progressive disclosure:

1. The root README explains what the system is and how to run it.
2. This directory explains stable architecture, responsibilities, and system
   invariants without requiring a reader to inspect every module.
3. A package README or module docstring explains provider- or component-specific
   behaviour close to the code.
4. Tests document observable edge cases and regressions.

Keep an architectural page focused on decisions that cross module boundaries.
Link to the owning package for implementation detail rather than copying it.
Update the relevant page when a public seam, data contract, transaction
boundary, or lifecycle rule changes.
