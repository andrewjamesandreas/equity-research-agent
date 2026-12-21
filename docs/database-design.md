# Database design and management

Postgres is the durable system of record. The schema is organized around a
`ResearchJob`: it owns a single analysis lifecycle and scopes its generated
data, while raw SEC filing evidence remains reusable across jobs.

## Structure

The diagram follows active evidence preparation and memo persistence. Legacy
facts and workflow identities from earlier workflows remain; see the
[retained-storage inventory](investment-graph.md#retained-storage-and-workflow-identities).
The retired investment-graph tables have been
[dropped](investment-graph.md#dropped-graph-storage).

```mermaid
erDiagram
    USER ||--o{ RESEARCH_JOB : owns
    SEC_RETRIEVAL_CONFIGURATION |o--o{ RESEARCH_JOB : pinned_by
    RESEARCH_JOB ||--o{ BRONZE_PROVIDER_PAYLOAD : captures
    RESEARCH_JOB ||--o{ SILVER_FACTS : standardizes
    RESEARCH_JOB ||--o| FINANCIAL_ACQUISITION : pins
    FINANCIAL_ACQUISITION ||--o| FINANCIAL_ANALYSIS_SET : publishes
    RESEARCH_JOB ||--o| RESEARCH_MEMO_RUN : selects
    FINANCIAL_ANALYSIS_SET |o--o| RESEARCH_MEMO_RUN : informs
    COMPLETE_ASSESSMENT_SET ||--o| RESEARCH_MEMO_RUN : informs
    RESEARCH_MEMO_RUN ||--o{ RESEARCH_MEMO_ATTEMPT : retains
    DOCUMENT ||--|| SEC_FILING_DOCUMENT : specializes
    SEC_FILING_PROCESSING_JOB ||--o{ SEC_FILING_PROCESSING_JOB_DOCUMENT : selects
    RESEARCH_JOB ||--o| SEC_FILING_PROCESSING_JOB : prepares_with
    SEC_FILING_PROCESSING_JOB_DOCUMENT }o--o| SEC_FILING_DOCUMENT : resolves_to
    SEC_FILING_DOCUMENT ||--o{ REGULATORY_FILING_CHUNKING_OPERATION : source_for
    REGULATORY_FILING_CHUNKING_OPERATION ||--o{ REGULATORY_FILING_CHUNK : owns
    RESEARCH_JOB ||--o{ SEC_EVIDENCE_PACKET : publishes
    SEC_FILING_PROCESSING_JOB ||--o{ SEC_EVIDENCE_PACKET : scopes
    SEC_RETRIEVAL_CONFIGURATION |o--o{ SEC_EVIDENCE_PACKET : identifies
    RESEARCH_JOB ||--o| SEC_RETRIEVAL_SCOPE : pins
    SEC_RETRIEVAL_SCOPE |o--o{ SEC_EVIDENCE_PACKET : restricts
    SEC_EVIDENCE_PACKET ||--|{ SEC_EVIDENCE_PACKET_QUERY : records
    SEC_EVIDENCE_PACKET_QUERY ||--o{ SEC_EVIDENCE_PACKET_CITATION : ranks
    REGULATORY_FILING_CHUNK ||--o{ SEC_EVIDENCE_PACKET_CITATION : cited_by
    SEC_EVIDENCE_PACKET ||--o| QUESTION_ASSESSMENT_BATCH : assessed_by
    QUESTION_ASSESSMENT_BATCH ||--o{ QUESTION_ASSESSMENT : contains
    QUESTION_ASSESSMENT ||--o{ CITED_PASSAGE : supports_with
    QUESTION_ASSESSMENT_BATCH ||--o| COMPLETE_ASSESSMENT_SET : publishes
```

## Tables by capability

| Area | Tables / models | Purpose |
| --- | --- | --- |
| Accounts | `user`, `browser_sessions` | Identity and browser credentials |
| Research jobs | `research_job`, `research_submission_control`, `trial_user_usage`, `research_allowance_events` | Ownership, submission pause, allowance accounting, and ResearchJob lifecycle (`pending`, `running`, `failed`, `completed`, `insufficient_evidence`). [`Status`](../src/database/research_jobs/models.py) owns the active and terminal groupings; trigger SQL repeats the active set, and a test keeps the two in step. |
| Retained sync metadata | `manifest` | Historical per-call metadata; active financial reuse uses acquisition checks. No model or migration defines the retired `sync_manifest` table, so a database that already has one keeps it unchanged |
| Bronze | `bronze_provider_payloads` | Raw provider JSON retained before Standardized Fact production |
| Bronze peers | `bronze_peer_sets` | One selected, unchanged provider Peer Set response per ResearchJob |
| Bronze TTM | `bronze_ttm_snapshots` | Optional subject and peer TTM responses and request-failure outcomes scoped to each ResearchJob |
| Silver statements and market data | Income statement, balance sheet, cash flow, market, key metrics, and economic tables | Retained historical facts and source lineage |
| Silver TTM | `silver_ttm_snapshots` | Versioned subject/peer TTM interpretations and explicit coverage gaps, with exact Bronze row and field lineage |
| Financial acquisition | `financial_acquisitions`, payload selections/members, TTM selections, and `financial_acquisition_checks` | Owned policy pins, immutable selected Bronze identities, and pending versus final optional outcomes |
| Financial analysis | `gold_financial_analysis_sets` | One immutable selected readiness snapshot and Financial Evidence Reference manifest per ResearchJob |
| Documents | `documents`, `sec_filing_documents`, `sec_filing_processing_jobs`, selected-set table, `regulatory_filing_chunking_operations`, `regulatory_filing_chunks`, `regulatory_filing_chunk_embeddings`, and SEC evidence packet tables | Immutable source evidence, SEC preparation, retrieval representations, and ResearchJob-scoped extractive packet provenance |
| Question assessment | `gold_question_assessment_batches`, `gold_question_assessment_sets`, `gold_question_executions`, execution attempts, batch budget reservations, `gold_question_assessments`, cited passages, evidence findings and finding passages | Pinned SEC question batches, claimed executions and published cited assessments |
| Research memo | `gold_research_memo_runs`, `gold_research_memo_attempts`, `gold_research_memo_interruptions` | Selected memo runs, their attempt history and interrupted-memo recovery state |
| Parser evaluation | `sec_parser_evaluation_runs`, `sec_parser_evaluation_comparisons` | Local parser revisions labelled by scorer version, filings digests, policy and tokenizer; training diagnostics, holdout aggregates, checkpoint status, and the base commit each comparison measured |
| Assessment evaluation | `assessment_evaluation_runs`, `assessment_evaluation_cases`, `assessment_evaluation_attempts`, `assessment_evaluation_reviews`, `assessment_evaluation_summaries` | Frozen evaluation-only inputs, outcomes, review and aggregate checkpoints |

### Package layout

Models in `src/database/` are grouped by capability, and repositories in
`src/database/crud/` mirror those groups. Each package owns the tables of one
capability in the table above, whatever their name prefix.

Evaluation tables are the exception. Their ORM models stay in `src/database/`
because migrations need them, but code that reads or writes only evaluation
records lives in the evaluation's package under `src/evaluation/`. Name a
dedicated repository module `evaluation_store.py`, as the
[extraction](../src/evaluation/sec_extraction/evaluation_store.py) and
[memo](../src/evaluation/research_memo/evaluation_store.py) evaluations do.
Nothing in `src/database/` or `src/app/` imports evaluation code.

```text
src/database/
├── base.py
├── session.py
├── failure_details.py
├── model_registry.py
├── accounts/
├── research_jobs/
├── financial/
├── question_assessment/
├── research_memo/
├── documents/
├── manifest/
└── crud/
    ├── base.py
    ├── claims.py
    ├── accounts.py
    ├── research_jobs/
    ├── financial/
    ├── question_assessment/
    ├── research_memo/
    └── documents/
```

| Package | Owns | Repositories |
| --- | --- | --- |
| [`accounts`](../src/database/accounts/) | Users and browser sessions | [`crud/accounts.py`](../src/database/crud/accounts.py) |
| [`research_jobs`](../src/database/research_jobs/) | ResearchJobs, submission control and research allowances | [`crud/research_jobs`](../src/database/crud/research_jobs/) |
| [`financial`](../src/database/financial/) | Bronze provider payloads and peer sets, Silver Standardized Facts, financial acquisitions, analysis sets and unavailability | [`crud/financial`](../src/database/crud/financial/) |
| [`question_assessment`](../src/database/question_assessment/) | Question assessment batches, executions, published sets and cited assessments | [`crud/question_assessment`](../src/database/crud/question_assessment/) |
| [`research_memo`](../src/database/research_memo/) | Research memo runs, attempts and interruptions | [`crud/research_memo`](../src/database/crud/research_memo/) |
| [`documents`](../src/database/documents/) | SEC filings, chunks, embeddings, evidence packets, and parser, assessment and memo evaluations | [`crud/documents`](../src/database/crud/documents/) |
| [`manifest`](../src/database/manifest/) | Retained per-call sync metadata | None; no code reads or writes the table |

The root modules hold shared infrastructure: [`base.py`](../src/database/base.py)
defines the declarative base and mixins, [`session.py`](../src/database/session.py)
the engine and sessions, [`failure_details.py`](../src/database/failure_details.py)
the stored failure-detail sanitiser, and
[`model_registry.py`](../src/database/model_registry.py) registers every model
module. [`crud/base.py`](../src/database/crud/base.py) holds the shared
repository base class, and [`crud/claims.py`](../src/database/crud/claims.py)
holds the claim-lost and job-inactive errors that question and memo
repositories share.

Bronze, Silver and Gold name data-quality stages and table prefixes, not
packages. Bronze retains raw provider payloads, Silver holds normalised
Standardized Facts, and Gold holds derived output such as analysis sets,
question assessments and research memos. Application code should use the
repositories or a deliberate service interface rather than constructing
cross-capability queries from agents.

### Package dependency direction

Dependencies point down: delivery code calls services, services call
repositories, and repositories use only DB-free contracts. `just imports-check`
enforces this with [import-linter](https://import-linter.readthedocs.io/)
contracts in [`pyproject.toml`](../pyproject.toml), and `just quality` runs it.
The stage surface contracts check direct imports; the others also check
indirect import chains. Imports under `TYPE_CHECKING` are skipped.

| Contract | Rule |
| --- | --- |
| Database below the application | `database` imports only `app.config` and `app.domain`, apart from the listed exceptions. |
| Application and database without evaluation | `app` and `database` never import `evaluation`. |
| Documents without ResearchJobs | `app.services.documents` never imports `app.services.research_jobs`, except through the listed database exceptions. |
| Application layers | From the top: `app.api` and `app.cli`; `app.task_queue`; `app.services`; `app.agents` and `app.external_apis`; `app.config`; `app.domain`. A layer imports only the layers below it. Packages that share a layer don't import each other. |
| ResearchJob stage surfaces | Outside `database`, `evaluation` and the stage itself, code imports only each stage's public modules, listed in the contracts' comment. |

Some repositories in `src/database/crud/` import contracts and pure policy
functions from `app.services`, and one imports an acquisition type from
`app.external_apis`. Those modules never import `database.crud`, so no runtime
cycle exists. The first contract lists each of these imports as a commented
ignore.

The ignore list records debt, so it only shrinks:

- Don't add an entry. Give a new repository input a home in `app.domain`, or
  keep the logic in the service that calls the repository.
- Remove an entry when its import goes. import-linter fails on an ignore that
  matches no import, so a stale entry can't remain.
- A contract module that `database.crud` imports must never import
  `database.crud`.

### What a repository checks

A repository locks, reads, writes, and maps rows. It keeps a check only when
the check needs the repository's row lock or a read made in the same locked
transaction. Examples are whether a claim is still live, whether another worker
completed the run, whether the job is still active, and which attempt number
comes next. Pure validation, which needs only values the caller already has,
belongs to the owning service. When the row it protects never changes after
publication, put the check on the contract type so no caller can skip it.

### Transaction ownership

The caller commits. Repository methods in `src/database/crud/` stage and flush
their changes but never call `commit()` or `rollback()`. The service, worker or
command that started the operation decides when its transaction ends. Its
commits are visible at that level, never hidden in a repository.

Some writes must be durable before slower work continues. Each one commits as
soon as it is staged:

- SEC filing processing commits its claim, selection, documents and outcome
  one step at a time, so progress survives a later failure.
- Chunking and embedding services commit each claim before they read, parse or
  encode, so no transaction stays open during that work.
- Question Set execution commits an unsearchable filing's accession before it
  raises, so the job's failure can name that filing.

A repository that finds a lost claim raises without ending the transaction.
The service still commits, with
[`commit_after`](../src/database/session.py), to release the rows that
the check locked. Other errors propagate uncommitted, and the owner of the
transaction handles them. A claim renewal, which runs in its own session, uses
that session's `begin()` block instead.

### Job lifecycle and workflow pins

[`ResearchJobLifecycle`](../src/database/crud/research_jobs/lifecycle.py) owns
every ResearchJob status transition. No other module changes `status`. Each
transition is a named method, listed with its allowed source states in the
module docstring. It stages the change in the caller's transaction and never
commits. A transition that concludes the job removes its memo-interruption
recovery state in the same transaction, so callers can't forget it. The
module lives in `src/database/crud/research_jobs/` because memo publication and the operator
recovery command must conclude the job inside their own transactions.

The caller commits. The worker's
[pipeline](../src/app/services/research_jobs/pipeline.py) commits each startup
or preparation transition in its own short transaction. Memo
publication and failure commit with the memo runner's transaction. Submission
commits a dispatch failure, and the `fail-sec-processing-job` command commits
operator recovery. Active preparation failure locks the ResearchJob before
reading memo selection in a fresh statement.
Once any financial memo run is selected, preparation failure cannot terminate that
memo-owned job, including between cancelled or expired claims. This lock order matches memo
selection and preserves completed/failed jobs. Before handoff, required preparation
failure still fails the active job. Memo-final transitions are fenced by the memo
runner's own claim and transaction, as described below.

#### Failure cause and detail

Every transition to `failed` saves `failure_cause` and `failure_detail` on
`research_job` in the same transaction. The cause is one of the fixed codes in
[`ResearchJobFailureCause`](../src/database/research_jobs/models.py), and a check
constraint limits the column to them. The detail is bounded internal text for
debugging and is never shown to users. Before it is saved,
[`failure_detail_for_storage`](../src/database/failure_details.py) removes NUL
characters, which PostgreSQL text columns reject, redacts any API key left in a
URL query string, and cuts the text to the column's length. FMP sends its key in
a request header, so redaction is a backstop rather than its only protection. The
same function prepares an SEC Filing Processing Job's failure detail and the
error message of a failed chunking operation or chunk embedding.

| Cause | Set by |
| --- | --- |
| `unsupported_legacy_job` | Startup of an unfinished job with another workflow or no pinned SEC retrieval configuration |
| `dispatch_failed` | Submission, when an upload or queue dispatch fails after acceptance |
| `sec_unavailable`, `sec_filing_unsearchable`, `sec_preparation_failed` | Preparation failure raised by SEC preparation, classified from the job's own SEC Filing Processing Job: an unavailable or unsearchable filing, another SEC job failure, or an empty Selected Filing Set |
| `preparation_failed` | Any other financial, SEC evidence, or assessment preparation failure, including a financial error while the SEC job has failed |
| `worker_stopped` | The `fail-sec-processing-job` operator command for a ResearchJob's own SEC job |
| `retired_research_format` | Nothing current; earlier releases set it for memo evidence that needed a retired writer |
| `memo_failed` | The memo runner's claimed failure transition |

[ResearchJob reports](../src/app/services/research_jobs/reports.py) map each
cause to its user message, beside the other outcome messages. The
[ResearchJob API](../src/app/api/endpoints/research_jobs.py) reports that
message. The SEC filing causes also read the safe
accession and chunking policy identifiers from the SEC job.

The migration that added the columns saved the cause of earlier failures whose
message came from saved SEC or memo evidence. Other earlier failures keep both
columns null and show the generic failure message.

### Workflow compatibility

Each ResearchJob pins an immutable `workflow_version`. The submission service
explicitly pins `financial_memo/v2` for new API submissions, and direct ORM
creation defaults to it. Raw SQL inserts keep the `financial_memo/v1` server
default. Workers run, resume, and restart only `financial_memo/v2` jobs, so a
job saved with any other version fails when it starts. The column keeps every
historical version so saved memos stay readable. The default-only migration changed future inserts without rewriting
existing jobs or graph records. Its downgrade restores the legacy insert default
and retains all saved identities.

The earlier workflow-pin migration still labels pre-existing jobs `legacy_graph/v1`.
A non-null check constraint rejects unsupported versions, and the
configuration-pin trigger prevents workflow reassignment.

Startup returns the saved version in its detached execution context, including
on retries. The worker uses the saved version to decide which durable
preparation outcomes are required. It rejects unfinished legacy workflows.
Submission replay keeps the persisted pin.

## Key ownership and integrity rules

Use the sections below for the owning storage contract:

- [ResearchJob ownership](#researchjob-ownership)
- [Financial evidence](#financial-evidence)
- [Question assessments](#question-assessments)
- [Memo persistence](#memo-persistence)
- [Provider and Silver evidence](#provider-and-silver-evidence)
- [SEC documents and processing](#sec-documents-and-processing)
- [SEC retrieval and packets](#sec-retrieval-and-packets)
- [Evaluation storage](#evaluation-storage)

### ResearchJob ownership

A `ResearchJob` is the main lifecycle boundary. Its Bronze provider payloads,
Silver facts, Gold publications and memo attempts are scoped to the job.

`user.is_trial` is an operator-controlled entitlement, independent of allowance
presence or password state. Its migration and insert default classify historical
and new accounts as trial. Trusted standalone SEC access requires an explicit
database change to `false`; client input cannot grant that entitlement. Existing
ResearchJob snapshots and owned reads remain valid when admission limits change.

#### Submission and allowance acceptance

Submission locks the owning user row, checks its owned submission UUID, and
commits the ResearchJob, immutable configuration pin, allowance charge, and audit
event together. The `(user_id, submission_id)` uniqueness constraint preserves
response-loss replay. Failed validation or creation rolls back every part. The
charge precedes uploads and dispatch and remains consumed after subsequent
failure. Worker attempts and result reads never change the allowance.

`trial_user_usage.run_limit` records total granted units and `runs_consumed`
records accepted jobs. Remaining allowance is `max(0, run_limit - runs_consumed)`;
a missing row grants none. The migration counts existing durable jobs for each
provisioned account and records historical charges. It preserves the unused
`runs_reserved`, `runs_completed`, and `runs_failed` counters without inferring
new accounting meaning from them. Historical jobs keep null submission identity.

`research_allowance_events` retains one charge per accepted job and trusted
operator adjustments with their reason and operator identity. Adjustment takes
the same user row lock as submission, including initial quota creation. It changes
granted units without deleting jobs or changing consumption. Downgrade refuses to
discard post-migration accounting history.

`research_submission_control` holds one row: the operator's release pause, with
its reason, operator, and time. Admission reads it with a shared row lock held
until commit. A pause therefore waits for in-flight admissions, and every job
accepted before it is visible as `pending` or `running` when a release checks
for active work. A replayed identity returns before this check, so it still
succeeds while paused. Memo resume reservations and standalone SEC filing
processing job submissions take the same lock. An interrupted memo with no queued
resume stays `running` but is not active work. A standalone SEC filing processing
job is active while `pending` or `running`. A ResearchJob's own SEC job counts
through that ResearchJob.

### Browser sessions and revocation

`browser_sessions` retains credential digests, owning users, fixed expiry times,
and the account credential version at login. Browser authentication joins the
current user version and active-account flag; raw cookie values are never stored.
The `user.credential_version` counter revokes both cookies and JWTs across API
processes. Reset transactions increment it and delete sessions atomically with
the password update. See the [authentication contract](api.md#revocation-and-bearer-compatibility)
for login serialisation and migration compatibility.

### Financial evidence

#### Financial acquisition selections

[`FinancialAcquisitionRepository`](../src/database/crud/financial/acquisitions.py)
pins one [acquisition policy](../src/app/domain/financial_acquisitions.py) per
owned ResearchJob, including history requirements, freshness windows and finite
request, retry, concurrency, company-count and time limits. Caller-owned short
transactions select one statement-payload group, quote and Peer Set, plus one
final outcome per requested TTM company. Identical selections recover their
saved identities; replacements and foreign-job evidence are rejected. Owned
terminal jobs allow recovery and identical replay but no new selections.

Requested TTM companies without outcomes remain unfinished; selected empty
responses and exhausted request failures remain final outcomes. Exhausted
optional Peer Set failures have separate safe diagnostics and an immutable
identity; they cannot be confused with an unfinished or empty successful set.

The job lock serializes selection, and source-row locks refresh cached evidence
before validating its category, subject and ownership. Composite foreign keys
retain exact owned Bronze rows. PostgreSQL guards prevent changing policy,
selected memberships, outcomes or referenced source content; deferred membership
checks require exactly the selected payload count. Recovery returns detached
state without provider calls. This callable repository does not publish a
Financial Analysis Set or activate financial memo preparation.

#### Cross-job acquisition checks

[`FinancialAcquisitionReuseRepository`](../src/database/crud/financial/acquisition_reuse.py)
retains immutable `financial_acquisition_checks` alongside selected category
evidence. A check records its actual upstream check time, content digest/change
time, observed reporting periods/change time and explicit source filing time.

Reused checks reference the original check without advancing its timestamps.
Historical selections without check metadata remain recoverable but cannot
establish cross-job freshness. Peer and TTM clones retain nullable original
Bronze source identities, matching provider-payload lineage; original request
and observation timestamps remain unchanged. The category synchronizer owns
short commit boundaries; the legacy ticker manifest is separate.

#### Financial Analysis Set publication

[`FinancialAnalysisSetRepository`](../src/database/crud/financial/analysis_sets.py)
publishes one selected Gold snapshot under the owned ResearchJob lock. The
[service](../src/app/services/research_jobs/financial_evidence/preparation.py)
validates neutral inputs against exact selected Bronze evidence and commits
real Silver TTM interpretations with Gold publication in one transaction.

The snapshot retains full inputs, optional outcomes, formula versions and
inputs, all supported peer metrics, median contributors, source times and gaps.
Retry-stable evidence identities belong to that exact selected set. Owned reads
validate schema, digest, complete manifests and live retained Bronze/Silver
evidence before detaching results; terminal jobs permit identical recovery.
Pure reference resolution uses that verified detached set.

[ResearchMemoRepository](../src/database/crud/research_memo/research_memos.py)
reloads both owned publications whenever it selects or recovers a memo run and
rejects a saved input that differs from them.

PostgreSQL guards reject publication updates/deletes and new TTM request
membership after publication. Existing acquisition foreign keys and source
guards retain the selected Bronze evidence. Bootstrap and Alembic install the
same table and guards. See [publication usage](standardized-facts.md#financial-analysis-set-publication).

#### Bronze TTM outcomes

[`BronzeTtmSnapshot`](../src/database/financial/provider_payloads.py) retains one company's
full TTM response or safe HTTP/transport failure outcome, its ResearchJob,
provider, company symbol, request and observation times. Successful empty
responses remain distinct from request failures. Transport failures have no
response observation timestamp. Database checks enforce coherent outcomes;
no fiscal year or reporting-period end is fabricated for these snapshots.

The [repository](../src/database/crud/financial/provider_ttm_snapshots.py) appends and reads
exact job-scoped evidence. The owned financial acquisition repository selects
final outcomes separately; the category reuse repository clones compatible
selections through the memo acquisition seam.

#### Bronze Peer Sets

`bronze_peer_sets` retains the provider/dataset identity, subject symbol,
credential-safe request parameters, original observation time and unchanged
JSONB response. Its unique ResearchJob foreign key pins the first selected
response, including an empty list. The [repository](../src/database/crud/financial/peer_sets.py)
serializes selection under the job lock, checks its subject, and returns the
original detached evidence on repeated saves. It never commits or replaces a
selected response; the acquisition service owns the short transaction.

### Question assessments

#### Assessment batches and completed executions

Gold Question Assessment Batches are unique per ResearchJob and published SEC
Evidence Packet. Each immutable batch pins the packet's exact Question Set and
an independent assessment configuration digest/snapshot. Composite foreign keys
enforce packet ownership and link each unique batch/question assessment to its
completed execution. Execution input snapshots/digests and application-owned run
identities remain recoverable.

Empty selections complete deterministically with
semantic `insufficient_evidence` and execution `completed`, without model messages,
usage, or provider latency.

The owned repository locks the active ResearchJob
and claims an execution before provider work. Completion atomically publishes
the validated output and successful audit under the current claim token;
matching publication reuses identities and conflicting content is rejected.

Under `READ COMMITTED`, publication can become visible after a reader has seen
an unfinished execution. The reader refreshes that execution before validating
the assessment against its model or deterministic origin; completed execution
and assessment records are immutable.

Provider, validation, size, budget, timeout and cancellation failures retain
typed diagnostics and ordered provider attempts, without a successful
transcript, proposal or assessment. Failure transitions also require the live
token. Terminal ResearchJobs support audit reads but receive no new writes.
See the [question assessment rules](../src/app/services/research_jobs/question_assessment/README.md#rules-to-keep).

#### Batch recovery

Owned batch recovery returns completed assessments and eligible unfinished
inputs in Question Set order, validating digests, job context, packet scope,
authoritative sources and supported schema/validator versions. It uses the
original configuration independently of local YAML. Live claims remain blocked;
failed, expired and historical unclaimed unfinished work is eligible for a new
atomic claim. Recovery grants no ownership and changes no lifecycle state.
See the [question assessment steps](../src/app/services/research_jobs/question_assessment/README.md#how-it-works).

#### Cited assessment publication

Cited Question Assessments publish their output, successful audit, findings,
passages and ordered support links in one caller-committed transaction.
Citation foreign keys and PostgreSQL guards bind them to the owned batch,
packet, question, stored chunk and SEC Filing Document. Recovery checks exact
excerpts, ranges, authoritative provenance and retained identities. Completed
content is immutable. Question messages, accepted proposals and invocation
diagnostics are retained with their own execution records. Each execution also
saves the exact annotated model input, frozen manifest, and local-to-canonical
passage mapping. The proposal remains separate from the
canonical assessment. Recovery verifies the manifest against authoritative
chunks without running current segmentation rules.
Model results use the saved citation contract on publication and owned reads;
canonical comparison preserves source ranges and links while ignoring generated
assessment identities.
See the [cited publication contract](../src/app/services/research_jobs/question_assessment/README.md#span-id-citations).

#### Assessment evidence retention

Retained Question Assessment Batches protect their original packets, query
outcomes and ranked citations from mutation or deletion. Existing foreign keys
retain stored chunks, chunking operations and source Documents; unreferenced
evidence remains cleanable. Object-store retention must also preserve the exact
source bytes. Recovery continues to reject content and provenance mismatches.

#### Question execution transactions

The [single-question runner](../src/app/services/research_jobs/question_assessment/README.md#how-it-works)
commits an expiring claim and detached input, closes that session before the
bounded model call, and publishes or records failure in a new session. Each
operation releases its transaction before provider work.

ResearchJob SEC
preparation invokes the bounded set executor and awaits committed complete
publication. Batch creation serializes on the owned active job before choosing
defaults; recovery retains the original snapshot. Live claims cause waiting.
Superseded claims cannot write or fail the job; the executor rechecks durable
progress after a stale worker loses its token.

`ResearchJobInactiveError` stops a delivery if the job becomes
terminal during assessment writes, without changing terminal state.

#### Complete Assessment Sets and owned reads

`gold_question_assessment_sets` publishes one immutable set identity per batch
with assessment IDs in pinned Question Set order. Publication requires exactly
one validated completed assessment for every question; poor semantic coverage
still counts as completed work. The ResearchJob lock serializes concurrent
publishers, and PostgreSQL guards enforce complete ordered membership.

Owned set and passage reads verify the original pins, packet relationships and
retained source metadata, including for terminal audit reads.

Complete-set reads and batch recovery are whole-batch reads. Each one
reconstructs a fresh authoritative input context: the packet, pins, and
distinct selected sources. Packet, configuration, prepared-policy, and scope
checks share those freshly read records. The read then batch-loads executions
and outputs and validates every execution, result, and citation relationship
in Question Set order. It does not re-enter the public single-question reader
for each result.

This context belongs only to that operation. No authority is cached on the
repository or session, so another read, even in the same transaction, rechecks
current sources and pins.

Completion reuses its freshly validated input and
current claim for existing-result checks while holding the job lock; it does not
re-enter the standalone assessment reader. Claim and publication locks remain
authoritative. The
[memo repository](../src/database/crud/research_memo/research_memos.py)
uses these owned reads in short independent sessions, checks the expected
set identity, and returns all ordered assessments plus the fixed permitted
passage map. On-demand passage reads retain exact excerpts and full stored
chunk context. The pipeline uses this publication and the saved financial
outcome for the durable memo run after both preparations finish.
See the [complete-set handoff](../src/app/services/research_jobs/question_assessment/README.md#how-it-works).

#### Question attempt history

`gold_question_execution_attempts` retains every attempt's identity, lifecycle,
provider audit and typed failure diagnostics. Reclaiming keeps the execution
identity, changes the attempt ID and token, and preserves prior diagnostics.
Historical failures predating claims retain their actual attempt ID with no
invented lease token or expiry. Claims last the pinned timeout plus 30 seconds
of publication grace and are not renewed. Completion and
failure require that token, fencing stale workers from newer work and completed
outputs. Interrupted work resumes through the original batch only while the
existing ResearchJob policy allows execution.
See the [claim definition](../src/app/services/research_jobs/README.md#words-used-in-every-stage).

#### Durable question budgets

`gold_question_batch_budget_reservations` retains one committed reservation
per provider request and reconciles it once with reported input/output usage.
The pinned batch row lock serializes reservations across concurrent question
workers. Failure persistence reconciles known response usage atomically with
the attempt audit when timeout or cancellation interrupts reconciliation.

Unknown usage, failed requests and crash-abandoned reservations retain
their full token allowance, so restarting does not restore spent capacity.

Batch request/token caps remain separate from per-question retry/timeout limits
and provider rate capacity. New batches also pin the shared provider capacity
policy identity in their configuration snapshot. Execution diagnostics retain
the applicable operational Redis caps and wait time; Redis rate reservations
are separate from these durable batch budgets and require no Gold migration.
See the [batch budget limits](../src/app/services/research_jobs/question_assessment/README.md#batch-limits).

### Memo persistence

#### Selected memo runs

`gold_research_memo_interruptions` records verified pre-selection failure and
its owned assessment publication. Its financial pin references a Financial
Analysis Set or the job's saved financial unavailability. An assessment set
needs a Cited Passage when financial evidence is unavailable. The job lock
serialises recovery reservations with
memo selection. The current delivery token stays valid until a replacement
reservation or a terminal job transition. A token with a deadline is queued.
A token without a deadline belongs to a delivery that reached the writer.
An active memo claim fences writing while the token allows recovery if the
writer stops. History can expose a selected writer
after its first claim expires or a cancellation is saved. Reserving a
delivery pins the evidence already selected by that writer.

`gold_research_memo_runs` selects one memo identity per ResearchJob, retaining
its owned Complete Assessment Set, complete input/provenance snapshot and
digest, saved writer configuration, timestamps, and terminal output or bounded
typed memo failure. Publication validates structure, ordering and references
against the original owned input; citation metadata comes from saved passages.

#### Financial versions and source guards

Explicit financial runs also select an owned Financial Analysis Set, retain the
complete v2 input and policy, and derive cited Financial Evidence References
from its saved observations, formulas, contributors and source metadata.
Recovery rechecks both selected publications and both citation namespaces.
When the saved configuration enables charts, the output snapshot also stores
the resolved values, periods and source IDs. Publication and recovery check
those values against the selected Financial Analysis Set. The run retains
chart-only source records alongside its other financial citations.
Financial database guards bind original versions, selected snapshot and formula
manifest to the exact owned financial set and reject altered cited provenance.
For a financial writer with no evidence lookup tools, the run guard requires a
span-based assessment batch, both inline evidence formats, one request and zero
retries. The guard also accepts the earlier two-tool policy. Downgrading to that
policy requires that the database contains no financial memo runs using inline
evidence without tools. [Memo guard migration](../alembic/versions/8109e3816a40_enable_inline_memo_writer.py)

Historical SEC-only inputs, content and digests retain their original rules
for reading; no new SEC-only run can be created.

#### Publication integrity

Matching successful publication reuses the identity; conflicting content is
rejected. PostgreSQL guards enforce set ownership, immutable original pins and
completed content, and authoritative citation snapshots. Owned recovery
revalidates retained input and output even for completed or failed jobs.
The filing table reader selects one published citation from the caller's
completed memo. It finishes the database read before opening the stored filing.
For a completed job with a successful memo, the questions endpoint reads the
ordered assessment summaries from that memo's immutable input. Opening a citation
checks the job owner and the published assessment set before returning the saved
passage. This includes evidence used by an individual question but omitted from
the memo. [ResearchJob reads](api.md#researchjob-endpoints)

Repositories never commit. Historical `legacy_graph/v1` job identities remain;
unfinished legacy jobs are rejected before preparation.

#### Atomic job outcomes

Memo publication and job completion commit in one transaction. Only a
`financial_memo/v2` job can claim memo work, so every publication concludes its
job. A historical `financial_memo/v1` memo requires a Financial Analysis Set.
The `financial_memo/v2` contract also permits filings-only inputs under the
saved financial unavailability.

Failure diagnostics and job failure likewise commit together under
the current unexpired memo token. Cancellation leaves the job active for
recovery. A stale token or observed old failure cannot fail a newer attempt;
unavailable failure storage cannot establish a terminal outcome. Matching-token
cleanup after an ambiguous successful commit reuses its memo and completed job.

The pipeline chooses a memo configuration from the saved workflow, assessment
version, and financial outcome. A new run uses the financial writer when the
job has a Financial Analysis Set, and the filings-only writer when it doesn't.

#### Selection validation

Memo selection and claiming share one transaction with one authoritative
Complete Assessment Set validation. Lifecycle writes reuse those verified
immutable pins within that transaction; each fresh transaction revalidates them.
This avoids repeated evidence reconstruction while concurrent deliveries wait
for the same ResearchJob lock.

#### Claims and attempt history

Memo claims serialize on the owned active ResearchJob and last the saved
timeout plus 30 seconds of publication grace. Publication and failure require
the current unexpired application token; stale workers cannot replace results.
Claiming, expiry checks and completion times read the database clock, the same
clock interruption recovery compares claims against.

`gold_research_memo_attempts` retains ordered running, expired, completed and
failed invocations, including bounded failure diagnostics and optional execution
timing/known usage. Historical attempts keep unknown usage. Recovery preserves
original pins and prior attempts; successful output is reused without another
invocation, including same-completing-token failure cleanup after an uncertain
commit. Stale tokens remain fenced. Terminal jobs allow reads but no generation.

The durable runner closes sessions before calls and contention waits, observes
its original attempt's retained failure even after a newer claim, and bounds
failure cleanup separately. See the
[memo recovery rules](../src/app/services/research_jobs/research_memo/README.md#rules-to-keep).

### Provider and Silver evidence

#### Bronze provider provenance

Bronze provider payloads are immutable ingestion records in practice and
retain provider/domain/dataset/request metadata alongside raw JSON. Reused
copies retain the original `observed_at` and a foreign key to the original
`source_provider_payload_id`; local `ingested_at` describes only the copy.
Historical rows keep unknown acquisition provenance as `NULL`.

#### Silver fact lineage

Silver rows retain `mapping_metadata` so a fact can be traced to its provider
evidence. Financial rows also retain known currency, units, period basis,
explicit duration, and original source observation time separately from
reporting period end and filing date. The metadata migration leaves these
fields nullable for historical rows. Current memo preparation reads its selected
Bronze statements and quote. The writer reads the resulting Financial Analysis Set.

#### Quote currency and retained legacy facts

`silver_market_data.currency` permits NULL for quote-only memo inputs when
trading currency is not reported. Existing legacy currency and beta values
remain unchanged. The nullable-currency migration refuses downgrade while
unknown-currency rows exist, preserving their evidence instead of inventing
a currency. Graph market/economic draft contracts and unused economic/key-metric
application repositories are retired; their ORM models, tables and historical
records remain registered for storage and migration compatibility.

### SEC documents and processing

#### Document inheritance

`Document` owns immutable object location, checksum, length, content type,
source URL, and acquisition timestamps. `SecFilingDocument` uses joined-table
inheritance: its primary key is also the parent `Document` primary key, while
it owns SEC-specific identity and submission metadata. The string-backed
`DocumentType` enum and a database check constraint keep polymorphic
discriminator values within the supported set.

#### SEC document identity

SEC Filing Document identity is `(cik, accession_number, document_name)` and
is unique. Jobs reach shared public evidence through their processing job's
selected-set table and do not own it. Reusing an identity requires both checksum and content length
to match; conflicting bytes fail without replacing stored provenance.

#### SEC document acquisition

SEC acquisition selects canonical identities, bulk-reuses existing joined SEC
Filing Documents, and persists only missing content through that hierarchy.
The contraction migration preserves any remaining legacy source evidence
before removing the obsolete Bronze SEC tables.

#### Standalone SEC processing jobs

A SEC Filing Processing Job records one ticker-scoped invocation and the
resolved selection, chunking, and embedding policies. Its Selected Filing
Set records each policy-selected identity before missing-document acquisition;
each row later links to the shared SEC Filing Document. A job cannot complete
until every selected identity is linked, while acquisition and downstream
failures remain durable, bounded terminal diagnostics without changing shared
evidence. An API-submitted job starts `pending`, belongs to its requesting
user, and is atomically claimed into `running` once; duplicate Taskiq
deliveries leave non-pending jobs untouched. The job has no lease, so a job
whose worker exited stays `running` until an operator fails it with
[`fail-sec-processing-job`](../src/app/cli/README.md#pause-research-submissions).
The shared documents, chunks, and embeddings remain independent of that user
ownership.

#### ResearchJob SEC preparation

SEC preparation links each ResearchJob to one owned SEC Filing Processing
Job. A database constraint requires the linked job's `research_job_id` to
match; that column is unique, so a second job cannot claim the same
ResearchJob. The SEC job freezes the ResearchJob's submission timestamp in
its filing-selection policy and uses SEC acceptance time to exclude filings
published later. Its complete chunking and embedding policy snapshots come
from the ResearchJob's pinned configuration. Redelivery compares both
snapshots before reusing the linked job, rejects mismatches, and never
replaces the job or its policies.

A document SEC keeps failing to serve is deleted from the job's selected
rows, and `selected_document_count` drops with it. Its identity, form and
reason move to the job's `unavailable_filings` JSON list, so completion and
packet checks still compare against a set whose every row is associated.

A failed job saves the filing it could not make searchable in
`unsearchable_accession`. When SEC did not serve a required filing,
`unsearchable_cause` is `sec_unavailable`. The failed ResearchJob then saves the
`sec_unavailable` cause, and its message says SEC was temporarily unavailable,
so a later retry may succeed. A null `unsearchable_cause` gives the ResearchJob
the `sec_filing_unsearchable` cause, whose message says the filing could not be
prepared for search.

The ResearchJob needs a completed, nonempty Selected Filing Set and complete
configured SEC Evidence Packet and complete assessment-set publication before
memo writing. Packet
recovery through `SecEvidencePacketRepository.get_for_research_job` requires
only the job and owning user IDs; the registered pin determines the Question
Set, search methods, fusion constant, and selected evidence K. Memo claims and
immutable publications govern replay; the graph-start marker is retained only
as historical data.

An empty set fails only the ResearchJob; terminal transitions
reject a late worker completion after failure. SEC jobs have no whole-job
lease or timeout. After an operator verifies that the worker exited,
`fail-sec-processing-job` locks the ResearchJob and then its SEC job, the order
SEC preparation uses. It fails both in one transaction through the preparation
failure path, so redelivery stops waiting. A new submission creates a distinct ResearchJob and linked
SEC processing job.

#### Chunking operations

A Regulatory Filing Chunking Operation is unique by SEC Filing Document,
the complete resolved chunking-policy identity and generation. Generation zero
contains the first result. A replacement gets a new operation and new chunk
IDs, so existing citations and embeddings still resolve. Short transactions issue an
expiring claim token and record attempts; object reads and parsing run after
the claim commits. Completion presents the current unexpired token and writes
every chunk with the completed operation state in one transaction. Failures
leave no partial Filing Chunk Set and retain bounded retry diagnostics.
The operation and the consuming job’s selected-document row store the observed
`parser_version`. A null value means the parser was unrecorded. A later retry
of a shared operation cannot change the observation saved for an earlier job.
A matching replay stores its verifier separately in `verified_parser_version`.
Each consuming job selects one operation per document. Historical jobs without
an operation ID retain their original generation-zero scope.

#### Immutable chunks

Operation-owned regulatory filing chunks are immutable evidence derived
directly from the SEC Filing Document's verified raw bytes. They remain
globally unique by deterministic chunk ID and unique by structural position
within their operation. Retrieval follows the operation to SEC identity,
source URL, and raw checksum without a derived-artifact join.
The same insert saves the chunk's versioned citation spans in the nullable
`citation_spans` column. These are the chunk's citable table rows, units,
footnotes, and nearby text, with table ranges, as offsets into the chunk. It
stays empty for chunks whose table structure cannot be projected exactly.
Chunks published before the column existed get their spans when their chunk
set is next reused. That update fills only an empty `citation_spans` column
and is the only change made to a stored chunk.

#### Embedding claims

Each regulatory-filing chunk can have one embedding per exact embedding
policy identity (policy/version, model/revision, dimension, and normalization).
Embeddings retain a pending, running, completed, or failed lifecycle, with
attempts, bounded diagnostics, retryability, and an expiring claim token.

Workers claim a bounded batch in a short transaction, then embed the
persisted immutable chunk text after that transaction commits. Embedding claims
last five minutes and renew every 30 seconds during model loading and encoding.
Each renewal uses a fresh, short session and extends the entire group only when
every persisted token is current and unexpired. Time is checked after row locks
are acquired; existing later expiry times are never shortened. Renewal preserves
attempt counts, policy identity, tokens, and vectors.

The service stops and drains renewal before completion or failure. These final
transitions refresh persisted ownership, including expiry renewed by another
session. Completion and failure require the current unexpired token, so expired work is
reclaimable and a stale worker cannot overwrite a newer attempt. A completed
vector is never a replacement for the immutable chunk evidence, nor is it
regenerated during retries.

### SEC retrieval and packets

#### Registered retrieval configurations

`sec_retrieval_configurations` retains complete resolved execution settings,
Question Set snapshots, execution digests, and descriptive provenance. Private
records belong to one user; application defaults have an explicit shared
scope.

Registration revalidates the configuration and its execution digest. Within
a scope, the same identity, version, execution settings, and provenance reuse
the existing record. Different provenance gets a separate record even when
execution digests match. Changed execution settings under an existing scoped
identity/version are rejected. Records in another scope never grant access or
take part in reuse. The optional source evaluation UUID has no foreign key and
needs no evaluation lookup.

The caller owns commit and rollback, so registration can share the submission
transaction. A PostgreSQL transaction lock serialises registration for each
scoped identity/version, including checks made before a record exists. Commit
promptly before awaiting another registration of the same identity. Every newly
submitted ResearchJob commits its `sec_retrieval_configuration_id` foreign key
in the same transaction as registration, before dispatch.

`get_by_id_private(record_id, user_id)` returns a shared default or that user's
private snapshot; another user's record and an unknown ID both return `None`.
`get_for_research_job` also requires the caller to own the ResearchJob and the
record ID to match its pin. Recovery validates the stored policies, Question
Set, and digests without YAML or evaluation-run lookups.

The repository exposes registration and reads only, and a database trigger
rejects every update. Referenced configurations cannot be deleted; a trigger
prevents replacing the job's pin. Unreferenced records remain deletable, while
deleting an owner with private records is restricted.

Historical jobs
retain an explicit `NULL` configuration without inferred champion provenance.
Terminal legacy jobs are preserved; executing a nonterminal unconfigured job
marks it failed with a configuration error before any acquisition. See the
[configuration lifecycle](../src/app/services/research_jobs/sec_evidence/README.md#retrieval-configurations)
for registration scopes.

#### Owned SEC retrieval

SEC filing retrieval is an application service, not a corpus-wide repository
query. It requires the completed SEC Filing Processing Job linked to an owned
ResearchJob. It resolves that job's pinned chunking and embedding policies and
ranks only chunks whose documents occur in its immutable Selected Filing Set.

Fixed-query accession, form, and section filters can only narrow this
candidate set. Results preserve SEC citation and policy provenance; raw
vectors remain within persistence.

Equal cosine scores use chunk ID order,
then fixed queries in a Question Set are pooled per question with reciprocal
rank fusion.

#### Pinned Retrieval Scope

`sec_retrieval_scopes` stores one immutable Pinned Retrieval Scope per newly
configured ResearchJob after complete SEC preparation. It retains chosen
canonical document identities and acceptance timestamps, the UTC submission
cutoff, and a verified snapshot digest. Composite foreign keys bind it to the
job's authoritative processing job and permanent configuration record/digest.

A ResearchJob row lock serializes initial publication; repeated preparation
recovers the existing pin. Scope updates are rejected by a database trigger.
Packet `retrieval_scope_id` references the same owned scope, and publication
and recovery validate every citation against its saved document IDs.

Historical configurations and packets receive no backfill and retain their
full Selected Filing Set. See the [scope contract](../src/app/services/research_jobs/sec_evidence/README.md#pinned-retrieval-scope)
for counts, availability cutoff, ties, empty groups, and evaluation behavior.

#### SEC Evidence Packet publication

A completed SEC Evidence Packet belongs to one ResearchJob and its completed
authoritative SEC Filing Processing Job. The repository publishes every
fixed query outcome in a dedicated session and transaction, including
successful empty results. The ResearchJob and SEC scope must be committed
before publication; rejected publication releases its lock without changing
the caller's read session. An incomplete or failed query set leaves no packet.

Each packet freezes the exact repository-owned Question Set content and
digest, then stores ordered query outcomes and ranked citation snapshots.
Outcomes identify both the fixed query and its search method; each method
preserves its own ranks, including empty lists. Existing packet outcomes
migrate and reconstruct as semantic search results.

#### Selected evidence

Configured packets recover selection K from their registered configuration
snapshot. The `selected_evidence` property of the
[packet contract](../src/app/services/research_jobs/sec_evidence/retrieval.py)
exposes each question's first K unique fused
citations while retaining all method outcomes and complete fused rankings.
Short and successful empty questions retain all available evidence. See the
[packet selection steps](../src/app/services/research_jobs/sec_evidence/README.md#how-it-works).

#### Owned assessment inputs

The [owned assessment input reader](../src/database/crud/documents/sec_question_inputs.py)
reconstructs one question or the ordered Question Set from that published packet,
verifying job ownership and scope before one batched read of distinct selected
chunk/operation pairs joined to source documents. It verifies stored checksums,
section locations, chunking policy and citation provenance without changing
selection or writing records. Its packet, configuration, processing readiness
and retrieval scope share one fresh reconstruction; standalone packet and scope
reads still authorize and validate independently.
See the [assessment input contract](../src/app/services/research_jobs/question_assessment/README.md)
for retained ResearchJob context, reporting periods, and deterministic digests.

#### Ownership and retention

Composite foreign keys require each citation's chunk to come from a document
in that job's Selected Filing Set. Ownership checks gate reads and publication.
The ResearchJob, Question Set ID, version, and retrieval policy identity reuse
matching completed packets and reject digest conflicts. Legacy diverse packets
remain historical; new RRF packets get a distinct identity. A ResearchJob with
no retained assessment batch can be deleted with its packet records and SEC
processing job, preserving shared documents, chunks, embeddings and source
objects. Retained assessment relationships reject that cleanup.

#### Configured query execution

The Question Set executor checks that this linked job has
a completed, nonempty Selected Filing Set before retrieval, runs fixed queries
in Question Set order through the ResearchJob-authorized retrieval path, and
returns an existing packet without repeating searches when its digest matches.

Configured execution loads the ResearchJob's registered Question Set snapshot,
retrieval mode, and RRF constant. Enabled keyword search produces
`rrf_hybrid/v1`; otherwise the packet uses `rrf/v1`. The champion uses v3
curated wording, five results per method per fixed query, and RRF K=60.

English PostgreSQL keyword search runs alongside cosine search when enabled;
curated wording falls back to each fixed query's semantic text. Both methods
apply exact prepared chunking and embedding policies, scope, filters, and
result limits before ranking. Each method reauthorizes the owned processing
scope and checks the prepared policies against the configuration.

#### Configuration pins and recovery

New packets retain `configuration_record_id` and
`configuration_execution_digest`. Composite foreign keys bind the record to
the ResearchJob pin and the digest to that record; a trigger rejects new
packets missing a configured job's identity. Lookup also matches the Question
Set digest and processing scope. Recovery validates the registered snapshot
and reconstructs deterministic RRF ordering using its stored constant,
including supported nondefault values. Publication requires every configured
query/method outcome in query order then method order. Repeated or concurrent
execution reuses a matching complete packet without repeating completed searches.

#### Historical packet compatibility

Historical packets retain NULL configuration identity and their original
retrieval policy. New packets are published only with the job's pinned
configuration, and the repository reads only configured packets.
The search-method migration refuses downgrade while keyword outcomes exist
to preserve their provenance.

Retrieval asserts the initially checked SEC job ID before each search method,
and publication checks it again under the ResearchJob lock, so a run cannot
switch Selected Filing Sets. The ResearchJob may still be running while the
packet is built.

### Evaluation storage

Detached memo evaluations record each dispatch in `memo_evaluation_attempts`.
The source memo supplies immutable evidence across attempts. Dated
`memo_evaluation_reviews` bind grades to the exact draft digest. See the
[memo evaluation guide](../src/evaluation/research_memo/README.md#inspect-a-memo-evaluation-by-attempt-id)
for the table keys. Large artifacts
are retained by checksum in private object storage.

#### Evaluation retrieval candidates

Evaluation retrieval uses a prepared scenario's document IDs and completed
chunking-operation IDs as database candidate predicates. It also requires
the complete embedding identity and applies fixed-query filters before cosine
ranking. The evaluator retains each query's ranked citations, then pools
unique chunk IDs per question using reciprocal ranks and stable chunk-ID ties.
Each result list carries its fixed-query ID and search method; a question can
pool multiple methods for the same fixed query. Span provenance keeps the
fixed-query IDs and records their associated methods without changing
citation identity or recovery scores.

#### Keyword candidates

A scenario can enable `postgres_fts/v1` keyword search alongside semantic
search. Both methods share candidate eligibility and provenance predicates.
Keyword search binds the fixed-query text to English `plainto_tsquery`, ranks
matches by descending `ts_rank` and chunk ID, and uses a GIN expression index
on `to_tsvector('english'::regconfig, chunk_content)`. Each method obeys the
query limit and contributes its own ranks to RRF, including successful empty
lists. The keyword policy and configuration are pinned in the scenario digest
and recorded with the run. See the
[evaluation guide](../src/evaluation/sec_retrieval/README.md)
for scenario configuration.

#### Keyword alternatives

Evaluation policy `postgres_fts/v2` also permits keyword alternatives. Each
entry uses `plainto_tsquery`; entries are joined with PostgreSQL tsquery OR
before one `ts_rank` ordering and shared result limit. Scalars retain the v1
behavior. The Question Set snapshot retains the exact alternative entries.

#### Evaluation runs and results

SEC retrieval evaluation runs are separate from ResearchJob evidence packets.
A run freezes the validated document set, scenario, golden set, and Question
Set snapshots plus their digests, evaluator and matching-policy versions, and
policy identities. Its digest key reuses a terminal run for identical inputs.
`policy_identities.retrieval` exposes the configured `mode` (`semantic` or
`hybrid`) and ordered `search_methods` alongside the shared RRF identity.
Missing or disabled keyword search means semantic mode. A data migration
adds these summaries to historical runs without changing their digest keys,
rankings, or scores.

Each labelled question gets one terminal result with query and pooled rankings,
matches, metrics, or bounded error detail. Aggregate metrics are stored only
after every question completes; failed runs retain their question outcomes.

#### Assessment evaluation checkpoints

Assessment evaluation storage is separate from ResearchJobs, production Question
Assessments and SEC retrieval rankings. The [checkpoint service](../src/evaluation/sec_extraction/checkpoint.py)
commits a run and every selected case input before assessment provider work.
Its run snapshot includes resolved assessment and reviewer configurations,
complete selected labels and evidence, limits, prices, source texts and hashes,
package versions, and explicit unknown metadata. Parent and comparison IDs link
related runs without changing frozen content. A readable method description does
not replace versioned execution identities.

For each case with evidence, the pending row also freezes the exact rendered
prompt, instructions, provider output schema, and their digest. Model-free empty
cases retain their structured input and mark the model-visible request absent.

Each case measurement and its known provider attempts commits before the next
case. Reviews retain verdicts or failures and have a database-enforced link to
the exact saved case output digest. Accepted proposals occur only inside
successful assessment audit snapshots; failure diagnostics do not populate that
field. The summary stores aggregate metrics and unknown usage after review.
The [evaluation store](../src/evaluation/sec_extraction/evaluation_store.py) loads
committed records by run ID using a fresh session. Incomplete runs retain their
pending cases; later reservation and replay controls build on these checkpoints.
Historical YAML reports remain readable by the existing local loader.

The [saved-run CLI](../src/evaluation/sec_extraction/cli.py)
inspects and checks committed records by run ID without provider calls. YAML and
JSON exports serialise the database rows, including pending cases and explicit
unknowns, without changing the original run. The `just sec-extraction-saved`
recipe exposes `inspect`, `check`, and `export` commands. Replay, rerun,
comparison and `check` read the run snapshot only through the
[frozen run reader](../src/evaluation/sec_extraction/frozen_run.py).
`check --require replay` checks installed citation versions and saved response
and attempt evidence. `check --require resume` checks that no review invocation
or reservation is unfinished. Each operation reports its own missing
prerequisites; see
[inspect saved database runs](../src/evaluation/sec_extraction/README.md#inspect-saved-database-runs).

## Schema management

Columns, tables and identities retained for historical workflows are catalogued
in the [storage compatibility inventory](investment-graph.md#retained-storage-and-workflow-identities).
Revision `270e464519b5` dropped the ten retired investment-graph tables and their
records; its downgrade recreates them empty. See
[dropped graph storage](investment-graph.md#dropped-graph-storage).
Revision `b3c213aa67af` dropped `sec_filing_document_research_jobs`, an SEC
Filing Document to ResearchJob association that no code wrote; its downgrade
recreates the table empty.
Revision `15c41c762431` deletes every ResearchJob that owns retired data: a
Question Assessment Batch not pinned to citation preset `span_ids/v1`, or a
Research Memo run saved with `memo-configuration/v1`, evidence-lookup tools,
no `prompt_version`, or `financial-memo/v1` to `v6`. It reads the saved
configuration snapshots and deletes the whole job with every dependent row,
including memo evaluation attempts and reviews and the job's financial,
Bronze, Silver, allowance and packet rows. Assessment evaluation runs of a
retired configuration go too. Surviving rows lose any reuse-source or parent
pointer to a deleted row. The upgrade suspends the immutability guards only
inside its own transaction; foreign keys stay enforced. Object storage is
unchanged. The downgrade cannot restore the deleted records.

### Selection and TTM integrity

Financial payload selection recovery verifies its member count against the saved
selection count. Incomplete saved selections fail as integrity errors rather than
silently producing shorter statement coverage. The callable financial preparation
service composes existing selection transactions without a new schema or
publication marker; its returned facts derive from those exact selected identities.

Silver TTM snapshots store the validated neutral snapshot contract as JSONB.
The unique Bronze identity, catalog version and original row index make
interpretation idempotent. A composite foreign key binds the Bronze source to
the same ResearchJob. Reusing a catalog version with different interpreted
content is rejected. Empty coverage and failed requests retain a snapshot-level
reason with source row index `-1`; successful response rows retain their original
zero-based index. Reporting dates and currency need not be present. Raw evidence
and unknown fields remain unchanged in Bronze.

### Register models and apply migrations

SQLAlchemy models are registered by `src/database/model_registry.py`, which
imports each model module once. Alembic uses that registry to discover
`Base.metadata`. A table missing from the registry is absent from autogenerate's
target, so autogenerate proposes dropping it. The
[registry and Alembic consistency test](../tests/database/test_alembic_models_in_sync.py)
fails when a module
under `src/database/` defines a table that importing the registry alone does not
register. Versioned changes belong in
`alembic/versions/` and are applied with
`PYTHONPATH=src uv run alembic upgrade head` against the
configured database URL. Alembic logging setup preserves existing application
loggers when migrations run in-process, so later memo failure and cleanup
diagnostics remain visible.

Models and migrations must describe the same schema. When a migration adds a
constraint, index, server default or comment, add it to the model too, naming
each constraint as the database names it. The same test upgrades a fresh
database to head and fails if `alembic check` reports any difference, including
server defaults. `alembic/env.py` skips the check constraints that `Enum` columns
create, because Alembic cannot match them to the models.

`alembic check` doesn't compare foreign key names, `NOT VALID` flags or the
length of a non-native `Enum` column, so keep those in step by hand. A
non-native `Enum` sets `length=None` when its migration created an unbounded
`VARCHAR`. Revision `15c41c762431` validates
`ck_question_execution_failed_diagnostics` after deleting the legacy failed
executions that lacked diagnostics; its downgrade marks it `NOT VALID` again.

`src/database/session.py` loads that registry and validates the mappings when
the shared session factory is initialized. This resolves string relationships
before database work in each Python process; it does not create or migrate tables.

### Historical migration compatibility

The Document-inheritance migration preserves existing SEC document IDs during
backfill and advances the new parent-table sequence afterwards. The later
contraction migration catches up any source rows written during the expand
window, retires artifact-backed chunks that lack whole-document operation
provenance, and removes the obsolete source and projection tables.
The embedding-normalization correction converts the original text column to a
Postgres Boolean, preserving existing `true` and `false` policy identities so
repository comparisons use the same type as the ORM model.
The SEC retrieval score migration adds a display `decimal` to stored exact
fractions in existing run and question metrics; new evaluations write both.

### Bootstrap and schema changes

Every schema comes from `alembic upgrade head`: local, deployed, and test
databases alike. The application never creates tables. The initial migration
also creates the Postgres `vector` extension needed by regulatory filing
chunks. Tests build their schemas the same way, so they exercise the migrated
triggers and functions; see
[the test guide](../tests/README.md#reuse-expensive-inputs-isolate-mutable-state).

Trigger and function SQL lives only in migrations. Each migration holds the
exact SQL it applied, inline, and imports nothing from `src/`, so later model
changes cannot alter what an applied migration runs. To change a guard, add a
migration that replaces the function or trigger; leave earlier migrations
unchanged. Models describe tables, columns, and constraints only, and
`alembic check` cannot see trigger drift.

When changing persistence:

1. Change the owning SQLAlchemy model and repository/interface together.
2. Generate or write an Alembic migration; inspect generated DDL and preserve
   existing data/constraints. Write trigger and function SQL inline in the
   migration.
3. Add a bare import of each new model module to `model_registry.py`. A new
   class in an already registered module needs no registry change.
4. Add focused database tests and an end-to-end service test for transaction
   boundaries or cross-ResearchJob isolation.

## Code map

- Models by capability: `src/database/research_jobs/`, `financial/`,
  `question_assessment/`, `research_memo/`, `documents/`, and `manifest/`; see
  [Package layout](#package-layout)
- Repositories: `src/database/crud/`, mirroring the model packages
- Session and model registration: `src/database/session.py` and
  `src/database/model_registry.py`
- Migrations: `alembic/`
- Database tests: `tests/database/`
