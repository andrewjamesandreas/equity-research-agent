# Runtime and configuration

This guide explains the local runtime and configuration ownership. The root
[README](../README.md) remains the quick-start guide; use this page when
changing infrastructure, environment settings, startup behaviour, or runtime
troubleshooting.

## Runtime topology

```text
FastAPI API -> Taskiq / Redis -> ResearchJob worker
     |                              |
     +-> Postgres <-----------------+
     +-> object storage              +-> LiteLLM proxy -> model providers
                                          |
                                          +-> Prometheus callback
```

| Service | Responsibility |
| --- | --- |
| Postgres | ResearchJobs, Bronze, Silver, and Gold data, document metadata, and memo evaluation attempts and reviews |
| Redis | Taskiq broker/result backend, payload synchronization locks, and shared Question Assessment provider admission |
| Object storage | User uploads, immutable raw SEC Filing Document bytes, and private memo evaluation artifacts |
| LiteLLM | Model-provider proxy, credentials boundary, and model routing |
| Prometheus | Receives LiteLLM metrics callback data |
| API and worker | Separate processes for client requests and long-running analysis |

The local Compose topology is defined in [docker-compose.yml](../docker-compose.yml).
The separate [production bundle](../deploy/README.md) runs the API, worker,
and Caddy frontend with explicit migrations, bucket setup, policy provisioning,
readiness checks, and persistent volumes.

The [frontend development server](../frontend/README.md#run-locally) serves HTTPS
and forwards API requests under the same browser origin. Set `BROWSER_ORIGIN`
to its exact address. `RESEARCH_API_TARGET` configures Vite's backend target and
contains no browser credentials. Production Caddy serves the static build and
proxies all API/auth paths under the configured website origin.

## Local setup prerequisites

Copy `.env.example` to your local environment file and replace its placeholder
provider credentials, JWT signing key and LiteLLM credentials. Set
`SEC_USER_AGENT` to an application name and a contact email you monitor; SEC
EDGAR requests fail with a configuration error until it is set.
`LITELLM_MASTER_KEY` must begin with `sk-` or application settings validation
fails. The API and worker run on the host, so their database, Redis, storage and
LiteLLM URLs use published localhost ports; `LITELLM_DATABASE_URL` is consumed
inside Compose and uses `litellm_db`.

Set `DB_IMAGE=pgvector/pgvector:1.0.0-pg16` in that file before first creating the
database. The example sets `postgres:16.16`, overriding Compose's pgvector default,
but the schema requires the `vector` extension. After `just infra-up` and
database readiness, run `PYTHONPATH=src uv run alembic upgrade head` before
starting the API. The API does not create or migrate tables at startup.
Keep `DATABASE_URL` consistent with Compose credentials. When it is unset, the
application uses the Compose defaults,
`postgresql+psycopg://postgres:postgres@localhost:5432/investment_db`.

Create the bucket named by `STORAGE_BUCKET` in the RustFS console at
`http://localhost:9001`, using the configured storage credentials. Compose
persists storage data, but neither it nor the application creates the bucket.

Before running a live memo evaluation, apply the migrations to the application
database and give the evaluator read and write access to the private bucket.
The evaluator stores the request and verifies its SHA-256 before calling LiteLLM.
It also stores reports and submitted drafts there. Application Postgres holds the
attempt ID, scores, and artifact references. [Inspect a memo evaluation by attempt ID](../src/evaluation/research_memo/README.md#inspect-a-memo-evaluation-by-attempt-id).

SEC configuration loading also requires the tracked
`src/app/services/documents/regulatory_filings/chunking_policies.yaml`
catalog. Champion YAML checks its inline policies against that catalog.
See the [representation policy guide](../src/app/services/documents/regulatory_filings/README.md).

## Configuration ownership

Application settings are loaded from `.env` by
[settings.py](../src/app/config/settings.py). Use [.env.example](../.env.example)
as the environment-variable reference. Settings fall into these groups:

- Database and Compose database credentials.
- S3-compatible storage endpoint, bucket, and credentials.
- Provider and model-provider API keys.
- SEC EDGAR User-Agent contact (`SEC_USER_AGENT`).
- Redis broker URL and analysis limits.
- LiteLLM proxy URL, master key, and proxy database/UI configuration.
- FastAPI JWT signing key and token expiry.
- Trial question, filing-count, text, and configuration-byte admission limits.

`TRIAL_MAX_QUESTIONS`, `TRIAL_MAX_FILINGS_PER_FORM`,
`TRIAL_MAX_QUESTION_CHARACTERS`, `TRIAL_MAX_QUERY_CHARACTERS`, and
`TRIAL_MAX_CONFIGURATION_BYTES` affect new trial admission only. Their defaults
and the trusted baseline contract are in the
[API guide](api.md#trial-workload-admission). Lower limits do not rewrite saved
snapshots or prevent worker recovery and owned reads.

Browser authentication uses HTTPS cookies and persistent database sessions.
Set `BROWSER_ORIGIN` to the public origin when the API runs behind a proxy.
Keep `PUBLIC_REGISTRATION_ENABLED=false` for the invited pilot. The
[authentication contract](api.md#browser-credentials-and-origin-checks) describes
origin checks, the fixed 24-hour expiry, and CLI compatibility.

Keep secrets in the environment; do not place real keys in source, documentation,
or LiteLLM configuration. [litellm_config.yaml](../litellm_config.yaml) maps
model names and reads provider credentials from its environment.

Every process that loads settings refuses to start until `SECRET_KEY`,
`STORAGE_KEY`, `STORAGE_SECRET` and `LITELLM_MASTER_KEY` are set; none has a
default. `SECRET_KEY` signs login tokens, so it must be at least 32 bytes and
must not be a placeholder from the examples. Generate one with
`python -c "import secrets; print(secrets.token_urlsafe(48))"`. Tests set their
own values in [conftest.py](../tests/conftest.py).

New SEC assessment batches use `gpt-6-luna` through Responses with `xhigh`
reasoning. New financial memos based on those span assessments use
`gpt-6.2-sol` through Responses with `low` reasoning. The gateway maps the aliases
to `openai/gpt-6-luna` and `openai/gpt-6.2-sol` with retries disabled.
The [memo policy](../src/app/services/research_jobs/research_memo/README.md#limits)
caps the single Sol request at 500,000 input tokens, 24,000 output tokens and
600 seconds. Existing batches and memos recover their saved settings.

Before enabling the Sol writer or restarting workers with the new defaults,
run `PYTHONPATH=src uv run alembic upgrade head` against the application database.
The migration updates the memo validation trigger to accept a financial writer
policy with no evidence lookup tools. The production Compose `migrate` service
runs the same upgrade. Restart LiteLLM to load the Sol route and keep the older
routes available for runs with saved policies. The
[SEC extraction evaluation](../src/evaluation/sec_extraction/README.md)
uses its own pinned configuration.

### Shared Question Assessment provider capacity

#### Why Redis coordinates admission

Provider rate limits must be shared across separate ResearchJob worker processes,
which may run on different machines. A Python counter object can coordinate
batches within one process, but each worker would have its own copy. Redis
already runs for Taskiq and gives every worker access to the same request/token
counters. A Lua script checks and reserves both allowances atomically, so two
workers cannot claim the same remaining capacity; key expiry resets the rate
window. Postgres transactions could also provide shared coordination. Redis was
chosen for its existing availability and suitability for frequent counter updates.

#### Worker and batch boundaries

Individual questions still run as bounded asynchronous tasks inside the
ResearchJob worker. Redis holds their shared rate state; the existing Taskiq
broker queues ResearchJobs rather than individual questions.

SEC preparation automatically creates or recovers the packet's assessment batch
and awaits complete durable publication. Financial preparation runs concurrently.
The writer starts once the assessment set and the financial outcome are durable
and there is evidence for a memo.
New batches snapshot the measured `sec_question` defaults through
[initial_configuration](../src/app/services/research_jobs/question_assessment/assessment_set.py),
including request/token budgets, retries, timeout, and concurrency. Recovery
uses the saved batch configuration even when defaults change. Live claims cause
cancellable one-second polling without holding sessions; expired work is
reclaimed under new tokens. Terminal jobs are not revived. This stage produces
durable assessments and evidence access for the financial Research Memo.

#### Application and gateway responsibilities

The enforcement point is the application's
[provider admission control](../src/app/services/research_jobs/question_assessment/provider_capacity.py),
immediately before each Question Assessment gateway attempt. All workers and
ResearchJobs use one Redis allocation across model aliases and both supported
gateway routes. LiteLLM remains the credentials and routing boundary.
Its [deployment rate checks](https://github.com/BerriAI/litellm/blob/main/litellm/router_utils/pre_call_checks/model_rate_limit_check.py)
check combined token usage after responses and permit requests on check errors;
its [Redis-backed key limits](https://docs.litellm.ai/docs/proxy/users)
can fall back to per-instance counters during an outage. Those controls do not
provide the atomic, fail-closed admission chosen for this workload, so it uses a
Redis Lua reservation instead of gateway-only enforcement.

#### Configure the shared allocation

| Environment setting | Default / purpose |
| --- | --- |
| `QUESTION_PROVIDER_CAPACITY_REDIS_URL` | Falls back to `BROKER_URL`; every worker must use the same Redis database |
| `QUESTION_PROVIDER_CAPACITY_SCOPE` | `sec-question-provider`; stable allocation key, shared across workers and aliases |
| `QUESTION_PROVIDER_CAPACITY_POLICY_ID` | `sec-question-provider/v1`; identity pinned in each new batch |
| `QUESTION_PROVIDER_REQUESTS_PER_MINUTE` | `60`; positive request admission cap |
| `QUESTION_PROVIDER_TOKENS_PER_MINUTE` | `120000`; positive combined input/output token admission cap |

#### Keep deployments compatible

These defaults allocate a share for Question Assessment traffic, rather than
discovering the provider account's quota. Memo-writer and other gateway
clients are outside this allocation; reserve their share separately. Keep the
scope stable across deployments, rate changes and policy versions: changing it
creates another independent allocation. Workers sharing a scope must agree on
the operational caps; mixed settings fail closed while the current window lives.

Every batch must pin the configured policy identity. Missing or mismatched pins
cannot dispatch a model call; historical results remain readable without
changing their configuration digests. Operational cap changes do not rewrite
saved batch request/token budgets. Applicable caps and scope are recorded with
each execution's diagnostics.

Roll out oldest-first admission to every process sharing the scope, including
Question Assessment workers and live SEC extraction evaluation runners. Older
processes share the rate counters but can bypass the waiting order.

#### Admit requests and settle usage

1. Atomically reserve one request and estimated input plus maximum output tokens.
   The 60-second fixed window begins with its first reservation. Workers share
   one queue per allocation. The oldest live waiter keeps its place across
   window resets, even when a smaller request would fit. Waiting counts towards
   the question timeout and spends no batch budget on initial admission.
2. Reserve and commit durable batch budget, then check admission again. A database
   lock wait cannot dispatch with an expired permit. If renewal must wait, the
   committed batch reservation remains charged under the interruption policy.
   A valid permit can dispatch immediately. An expired permit rejoins the queue.
3. Dispatch the request, then settle the permit from the known outcome:

| Outcome | Capacity settlement |
| --- | --- |
| Successful response with usage | Return unused tokens. |
| Dispatched failure or missing usage | Retain conservative allowances until expiry. |
| Undispatched permit | Return both request and token capacity. |
| Reported token overage | Consume further capacity and block later admissions. |

The saved tokenizer estimate is not an exact provider token count. Fixed windows
can burst across their boundary, so size the allocation for upstream rate semantics.
Provider capacity controls rate, the per-batch semaphore limits simultaneous
questions, and Postgres budgets cap cumulative work across retries and recovery.

#### Outages and restarts

Redis outages prevent new dispatch; settlement outages retain allowances until
expiry while preserving responses and cancellation. Cancellation removes the
waiter. Active waiters renew a 30-second queue lease. If a worker exits before
cleanup, its queue place expires within 30 seconds. The Compose Redis service
uses AOF with `appendfsync always`, persistent storage and `noeviction` so worker
and Redis restarts do not intentionally reset a live allocation. Production
Redis must preserve these guarantees; do not flush or evict admission keys.

The gateway configuration disables SDK/router retries and fallbacks, and each
question request forces `x-litellm-num-retries: 0`, so application retries always
acquire a fresh permit. Keep these gateway settings when deploying custom routes.

## SEC retrieval configuration

Versioned SEC retrieval configurations are owned by the
[SEC evidence package](../src/app/services/research_jobs/sec_evidence/README.md).
Its strict YAML loader resolves the application champion or a private file into
an immutable Question Set and policy snapshot with an execution digest. This
loader and immutable configuration registry are available independently.

Submission commits the registered snapshot's ID with each new ResearchJob
before dispatch; later champion changes apply only to new submissions and must
use a new configuration identity or version. Registration freezes the complete
resolved snapshot in Postgres without an evaluation lookup. Historical jobs
retain a `NULL` reference, and nonterminal unconfigured jobs fail before work
starts. SEC preparation recovers the registered snapshot by pinned ID and uses
its complete chunking and embedding policies. It does not reload configuration
source files; incompatible existing processing-job snapshots fail explicitly.

### Standalone processing policies

Standalone SEC submissions also resolve the champion and snapshot its chunking
and embedding policies before dispatch. The processing service requires explicit
policies rather than selecting Python defaults. The
[policy catalog](../src/app/services/documents/regulatory_filings/README.md)
preserves reserved chunking and embedding definitions; configuration loading and retrieval
reject mismatched settings under those identities.

## Startup and schema lifecycle

The API lifespan initializes database metadata and starts the Taskiq broker. A
separate Taskiq worker executes queued analysis and independently submitted SEC
Filing Processing Jobs through their service-level run commands. Each message
carries only the durable job identity; SEC job lifecycle and outcome remain in
Postgres rather than the Redis result backend. The root README's commands
therefore require both the API and worker for an end-to-end request.

New jobs are queued on a Redis stream named for the newest numbered SEC
chunking policy supported by the submitting image (for example,
`taskiq:sec_document:v27`). A worker listens to its own stream and the
original `taskiq` stream. If only an older worker is running, a new job stays
pending in Redis. Start a worker from the same release as the API to pick it
up. The production worker readiness probe uses the same stream. Apply
migrations before starting the release.

The worker runs only the current parser, so it no longer listens to
`taskiq:sec_document:v26`. Before deploying the release that retired v26, let
the running workers drain that stream. A job that requires a retired parser
fails with a reason that asks the user to submit a new job.

At submission, Postgres records the parser required by the selected policy.
At claim, the worker records the locally installed parser that satisfies that
requirement. For v26 and v27 chunk publications, Postgres checks the actual parser
for that attempt and verifies the saved number of chunks. The guard still
admits v26, which no worker now publishes. Adding a numbered
production policy requires a parser release record and, for a fenced release,
a publication-guard migration. See
[Add a parser release](../src/app/services/documents/regulatory_filings/README.md#add-a-parser-release). Existing jobs retain their original saved state.

`just worker` starts two worker processes with one active Taskiq task per process
(`--workers 2 --max-async-tasks 1`). The production bundle retains one process
with one active task (`--workers 1 --max-async-tasks 1`). Additional tasks wait
before entering application processing or claiming embedding rows. Financial/SEC
preparation and Question Assessment concurrency within a task are unchanged.
Each SEC preparation invocation owns its
[document/query adapter](../src/app/services/documents/README.md#local-embedding-models);
workers do not share model objects between processes.

`POST /analyze` pins `financial_memo/v2` and its SEC retrieval configuration
before queue dispatch. The existing analysis task sends that identity to the
versioned memo pipeline through the standard Taskiq worker. Validated memo
publication completes the job. Jobs with unsupported workflow pins require
explicit migration or a new submission.

### Apply schema changes

For an existing or shared database, apply versioned schema changes with
`PYTHONPATH=src uv run alembic upgrade head`. Alembic loads the registered
SQLAlchemy metadata through
[alembic/env.py](../alembic/env.py); model registration and application-session
setup are owned by [model_registry.py](../src/database/model_registry.py) and
[session.py](../src/database/session.py).
The shared session module configures ORM mappings before database work; schema
creation and migrations remain separate operations.

## Operational boundaries

- The API can wait only up to the configured task timeout; a `202` response
  means the client should poll the job rather than retry submission.
- Provider synchronization uses Redis locks scoped to acquisition category and
  company symbol. Its data
  freshness and reuse policy belongs to the data-pipeline guide, not here.
- Embedding work renews its five-minute claim every 30 seconds while loading or
  encoding. The lease is an ownership deadline, not a total model runtime limit.
  Renewal stops when the worker exits or sleeps; expired tokens cannot publish
  results. A heartbeat does not prove model progress. Abandoned running SEC jobs
  still need operator verification and manual recovery, as described in
  [SEC preparation recovery](database-design.md#researchjob-sec-preparation).
- Each financial preparation attempt has a saved deadline, 120 seconds by
  default. A definitive FMP denial can finish the branch earlier. The deadline
  is independent of each SEC question's pinned limits and the API caller wait.
- The memo writer uses the saved evidence selection. Expiring claims fence
  completion and failure. Redelivery reuses saved successful work.
- Preparation failure fails the ResearchJob before memo selection. Once a memo
  claim owns the result, its fenced transactions control terminal transitions.

For those application semantics, see [end-to-end user flow](user-flow.md),
[data-engineering pipelines](data-engineering-pipelines.md), and
[agent runtime](investment-agents.md).
