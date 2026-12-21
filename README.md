# Research Desk

Research Desk writes an investment research memo for a US-listed company from
its SEC filings and financial data. It puts a fixed set of research questions
to the filings, grades how well the evidence answers each one, and writes a
memo in which every claim cites the passage behind it. Code, not the model,
performs the financial calculations, and the memo states what the evidence
could not answer.

![The public Apple example: the memo's investment question and headline figures](docs/images/hero.png)

## What a reader sees

Each memo claim opens to its lineage: the claim, the source passage, and the
filing excerpt it came from.

![A memo claim opened to its SEC source passage and filing excerpt](docs/images/citation.png)

Every research question carries a graded status (answered, partial,
conflicting or insufficient), the passages behind it, and what is still
missing.

![104 research questions graded by evidence coverage](docs/images/questions.png)

## How it works

Each analysis runs as a **ResearchJob** on a Taskiq worker. The job prepares
SEC evidence and financial data, then writes and validates the memo. The memo
is saved in the same transaction that marks the job complete.

```mermaid
flowchart LR
    API[FastAPI] --> Queue[Taskiq queue]
    Queue --> Job[ResearchJob worker]
    Job --> Finance[Prepare financial data]
    Job --> SEC[Prepare SEC evidence and assessments]
    Finance --> Memo[Write and validate memo]
    SEC --> Memo
    Memo --> Save[Save memo and complete job]
    Save --> Read[Read memo with ownership check]
```

| Stage | What happens | Guide |
| --- | --- | --- |
| Filings | Parse SEC HTML into Items, chunk it, and embed the chunks | [Data pipelines](docs/data-engineering-pipelines.md) |
| Retrieval | Run each question's fixed queries with hybrid search and rank fusion | [SEC evidence](src/app/services/research_jobs/sec_evidence/README.md) |
| Assessment | Answer each question from cited passages, under pinned model limits | [Question assessment](src/app/services/research_jobs/question_assessment/README.md) |
| Financials | Fetch statements and peers from Financial Modeling Prep and compute comparisons in code | [Data pipelines](docs/data-engineering-pipelines.md) |
| Memo | Write the memo from saved assessments and figures, then validate every citation | [Memo writer](src/app/services/research_jobs/research_memo/README.md) |

[GLOSSARY.md](GLOSSARY.md) defines the project's terms.

## Measured, not assumed

Each stage that depends on a model or a heuristic has an evaluation that runs
beside the application and records dated results.

| Area | Headline result | History |
| --- | --- | --- |
| Filing parser | Release v25 recovered the exact labelled outline for 436 of 458 development filings, up from 333 under v24 | [Parser results](src/evaluation/sec_parser/evals.md) |
| Retrieval | 90.06% macro recall of labelled evidence at K=8 on the Apple benchmark, with 400-token chunks and hybrid search | [Retrieval scores](src/evaluation/sec_retrieval/evals.md) |
| Assessment | 12 of 12 questions passed on the Span-12 benchmark after a prompt change and higher reasoning effort, up from 5 of 12 | [Extraction scores](src/evaluation/sec_extraction/evals.md) |
| Chunking | A full 10-K chunks in 1.97 s; the previous method timed out after 600 s | [Chunking timings](src/evaluation/chunk_time_benchmarking/evals.md) |

These benchmarks are small and partly labelled with model assistance. Each
history states its benchmark's limits next to its scores. The
[evaluation guide](src/evaluation/README.md) maps every workflow.

## Engineering

- **Stack:** Python 3.12, FastAPI, async SQLAlchemy, PostgreSQL with pgvector,
  Taskiq on Redis, pydantic-ai through a LiteLLM gateway, and a React and
  TypeScript frontend.
- **Boundaries:** import-linter contracts enforce the layering. For example,
  production code never imports the evaluation package.
- **Tests:** the test suite is larger than the source. Integration tests run
  against a disposable PostgreSQL per worker, and saved records are pinned so a
  refactor cannot silently change them.
- **Checks:** ruff, the ty type checker, the import contracts and a
  documentation link checker run on every change.
- **Deployment:** a container bundle serves the frontend and API over HTTPS
  through Caddy. See [container deployment](deploy/README.md).

## How it was built

I built this with AI coding agents. I set the architecture and design
decisions, wrote the tickets, and reviewed every change. Agents implemented
most of the code in isolated branches. Every change had to pass the tests, type
checks and import contracts, and changes to model-facing behaviour were measured
with the evaluations above.
[AGENTS.md](AGENTS.md) holds the instructions the agents work from.

## Find your way around

```text
src/
├── app/          API, CLI, task queue, services, agents, provider adapters, domain
├── database/     Table models and repositories
└── evaluation/   Measurement workflows that run beside the application
frontend/         React and TypeScript website
alembic/          Database migrations
deploy/           Container bundle and release scripts
docs/             Architecture guides and decision records
tests/            Unit and integration tests
```

| To change | Start with |
| --- | --- |
| An HTTP endpoint or authentication | [API](docs/api.md) |
| The job pipeline from ticker to memo | [ResearchJob services](src/app/services/research_jobs/README.md) |
| SEC filing parsing, chunking or embedding | [Document services](src/app/services/documents/README.md) |
| Which filing passages each question gets | [SEC evidence](src/app/services/research_jobs/sec_evidence/README.md) |
| How questions are answered and cited | [Question assessment](src/app/services/research_jobs/question_assessment/README.md) |
| How the memo is written and validated | [Memo writer](src/app/services/research_jobs/research_memo/README.md) |
| Financial calculations | [Financial analysis](src/app/domain/financial_analysis/README.md) |
| The database schema or a repository | [Database design](docs/database-design.md) |
| An evaluation | [Evaluation](src/evaluation/README.md) |

The [architecture guide](docs/README.md) has a system overview and a full list
of changes and their guides.

## How to run

For the container bundle, follow [container deployment](deploy/README.md). For
local development you need Python 3.12 or newer, `uv`, `just`, Docker Compose
and Node 22.12 or newer.

1. Install the dependencies:

    ```bash
    uv sync --locked --all-groups
    just frontend-install
    ```

2. Copy [.env.example](.env.example) to your local environment file and replace
   its placeholders. [Configuration ownership](docs/runtime-configuration.md#configuration-ownership)
   explains each setting.
   - Set `DB_IMAGE=pgvector/pgvector:1.0.0-pg16`; the database needs the
     `vector` extension.
   - Set the provider credentials and a LiteLLM master key that starts with
     `sk-`.
   - Set `SECRET_KEY`, the storage bucket name, and
     `BROWSER_ORIGIN=https://127.0.0.1:5173`.
3. Start Docker, then start the infrastructure. When Postgres accepts
   connections, apply the migrations:

    ```bash
    just infra-up
    PYTHONPATH=src uv run alembic upgrade head
    ```

4. In the RustFS console at `http://localhost:9001`, create the bucket named by
   `STORAGE_BUCKET`. The application does not create it.
5. Start the API, the worker and the frontend together:

    ```bash
    just dev-up
    ```

6. Create an account to sign in with. Public registration is off by default:

    ```bash
    PYTHONPATH=src uv run python -m app.cli.main provision-trial-user
    ```

    It prints a username and temporary password once. Sign in at
    `https://127.0.0.1:5173`; the site asks you to choose a new password
    before anything else. [Account helpers](src/app/cli/README.md#provision-a-trial-account)
    covers password resets.

The API runs at `http://localhost:8000`, with interactive documentation at
`/docs`. The frontend runs at `https://127.0.0.1:5173`; accept its local
development certificate. Press Ctrl+C to stop all three processes, and run
`just infra-down` to stop the infrastructure. The [user flow](docs/user-flow.md)
walks through submitting an analysis and reading the memo, and
[runtime configuration](docs/runtime-configuration.md#local-setup-prerequisites)
covers the remaining prerequisites.

## Tests and checks

| Command | Runs |
| --- | --- |
| `just quality` | Formatting, lint, types, import contracts and documentation links |
| `just test` | The complete suite on four workers; Docker must be running |
| `just test-unit` | Tests without the `integration` marker |
| `just frontend-test` | Browser tests; install Chromium once with `just frontend-browser-install` |

The [test guide](tests/README.md) covers worker counts, saved reports, CI and
how to design new tests.

## Licence

This project is available under the [MIT License](LICENSE).
