# API

This guide describes the HTTP boundary: authentication, ownership, endpoint
contracts, and response timing. Read it when changing a route, schema,
authentication rule, or client integration. For the user-visible lifecycle of
an analysis, see [end-to-end user flow](user-flow.md).

Routes are grouped in [`app/api/endpoints`](../src/app/api/endpoints/README.md):
`sec.py` owns standalone SEC routes and `research_jobs.py` owns ResearchJob
routes. [`main.py`](../src/main.py) composes the groups at their existing paths.

## Authentication and ownership

Invited users receive operator-provisioned credentials. Public registration is
disabled by default (`PUBLIC_REGISTRATION_ENABLED=false`). Browsers authenticate
with `POST /auth/session`; CLI clients exchange credentials for a bearer token
at `POST /auth/token`. Analysis endpoints accept either credential. A user whose
password must be changed receives `403` from
normal application endpoints until they use `POST /trial/change_password`.

| Endpoint | Request | Result |
| --- | --- | --- |
| `POST /auth/register` | JSON `username` (3–30 characters), `email` (3–100), and `password` (8–128) | `403` when registration is disabled; otherwise `201` with safe identity or `409` for a duplicate |
| `POST /auth/token` | Form-encoded `username` and `password` | `access_token` and `token_type`; `401` for invalid credentials or an inactive account |
| `POST /auth/session` | Same-origin form-encoded `username` and `password` | Safe identity and persistent browser cookie; `401` for invalid credentials |
| `GET /auth/session` | Browser cookie or bearer token | Safe identity including `must_change_password`, even when a password change is required |
| `DELETE /auth/session` | Same-origin request | `204`, server-side revocation of the presented cookie, and cookie deletion |
| `POST /trial/change_password` | Authenticated JSON `old_password`, `new_password`, and `retyped_new_password` | `204` after a successful change; `400` if the current password is wrong |

Send the token as `Authorization: Bearer <access_token>`. Tokens expire after
`ACCESS_TOKEN_EXPIRE_MINUTES` (30 minutes by default). The
[user flow](user-flow.md#2-create-an-account-and-authenticate) shows registration
and token requests.

### Browser credentials and origin checks

The `__Host-research_session` cookie is `Secure`, `HttpOnly`, `SameSite=Strict`,
and restricted to `/` without a domain attribute. Use HTTPS for browser login,
including local browser testing. The server stores only a SHA-256 digest of its
random credential. Both the cookie and database session expire 24 hours after
login; reads do not extend that deadline. Expiry and logout do not cancel jobs.

Login, logout, and every cookie-authenticated mutation require an exact `Origin`
match. This includes multipart uploads and password changes. Configure
`BROWSER_ORIGIN` as the externally visible origin, without a trailing slash,
when using a proxy. Otherwise the request's base origin is used. Missing and
`null` origins are rejected. Bearer API calls need no origin header; an explicit
invalid Authorization header never falls back to a browser cookie.

The [frontend session provider](../frontend/src/features/auth/README.md) restores
identity on navigation and rechecks active sessions on focus and visibility
changes. Authentication failure clears private state. Account changes remount
the protected workspace, preventing the previous account's history from persisting.

### Revocation and bearer compatibility

Each credential is checked against the account's persisted `credential_version`.
The operator reset in the [accounts service](../src/app/services/accounts.py)
calls
[`BrowserSessionRepository.revoke_all_credentials`](../src/database/crud/accounts.py)
in the same transaction as the password reset. It increments the version and
deletes existing browser sessions. Login and password changes serialise with
resets on the user row. Clearing `must_change_password` never resets the version,
so old bearer tokens stay invalid. A required password change preserves the
current post-reset session or token.

Operators use the trusted
[`reset-user-password` command](../src/app/cli/README.md#reset-an-existing-account-password)
for forgotten passwords. Its transaction preserves the existing account,
research, and allowance while committing a temporary password, mandatory change,
and revocation together. Credentials are printed once after commit. There is
no public reset endpoint; the authenticated password-change endpoint still
requires the current password.

The migration starts existing accounts at version zero. JWTs issued before
this change lack the required `ver` claim and require a fresh login. The CLI
continues using `/auth/token` and bearer headers. Session and revocation state
survive API restarts and are shared across processes through PostgreSQL.
The migration refuses downgrade while any account retains a nonzero credential
version, preventing rollback and reapplication from restoring revoked JWTs.

Client-facing ResearchJob queries are always filtered by the authenticated user.
Background work uses a separate internal lookup because it runs without a user
request context.

## SEC Filing Processing Job endpoints

| Endpoint | Purpose | Availability |
| --- | --- | --- |
| `POST /sec-filings/ingest` | Store selected raw SEC primary documents and return their identities and SHA-256 checksums | Operator-trusted accounts |
| `POST /sec-filing-processing-jobs` | Persist and queue one independently requested ticker-scoped SEC evidence preparation job | Operator-trusted accounts |
| `GET /sec-filing-processing-jobs/{id}` | Return the caller's durable lifecycle, counts, and bounded failure detail | Owned job only |

The submission body is JSON with a `ticker`, checked as for
[`POST /analyze`](#submit-a-job). The server resolves the champion
retrieval YAML before creating the job and snapshots its complete chunking and
embedding policies. Filing selection remains application-owned; callers cannot
override these settings through this endpoint. Invalid champion configuration
creates no processing job and queues no work. Workers recover the persisted
policies without rereading the champion, so later YAML changes affect new
submissions only.

Submission returns `202` with a durable job identity and `pending` status.
During an operator's release pause, it returns `503` with the
`Research-Rejection-Reason` header `submissions_paused` and creates no job.

The Taskiq message carries only that identity. Status reads the database, so it
does not depend on Redis result retention or API process lifetime. Repeated
submissions create distinct owned jobs, while their selected SEC Filing
Documents and compatible chunk/embedding evidence remain globally reusable.

Raw ingestion accepts JSON `ticker` and optional `as_of` timestamp. It uses the
default 10-K, 10-Q, and 8-K primary-document policy and returns the effective
policy with each document's CIK, accession, name, and stored SHA-256. The
selection uses current SEC submission metadata, optionally cut off at `as_of`;
a ticker alone does not identify a permanent filing set. Existing documents
are reused after raw-byte verification. A checksum conflict returns `409`.
This route starts no processing or research job.

Trial accounts receive `403` from both submission routes before provider work,
configuration loading, or job creation. Owned status reads remain available.
ResearchJob workers prepare their linked evidence internally without calling
these standalone HTTP routes.

## ResearchJob endpoints

| Endpoint | Purpose | Availability |
| --- | --- | --- |
| `POST /analyze` | Create and queue one ResearchJob; accepts `ticker`, optional `prompt`, research `files`, optional `sec_retrieval_configuration` YAML upload, and `wait` query parameter | Authenticated users |
| `POST /research-jobs/{id}/memo/resume` | Queue memo-only recovery with the original evidence selection | Owner of an interrupted financial memo job |
| `GET /research-jobs/defaults` | Read the versioned custom-research defaults and active limits | Authenticated users |
| `GET /research-jobs` | List the caller's jobs, newest first, including whether each uses a custom configuration | Authenticated users |
| `GET /research-jobs/{id}/memo` | Return the saved Research Memo, assumptions, ranked Research Backlog, Cited Passages, and selected financial evidence when present | Owned job with a saved successful memo, independently of job status |
| `GET /research-jobs/{id}/memo/citations/{passage_id}/tables` | Read table layout projected from saved filing HTML for a published Cited Passage | Citation in the caller's saved memo only |
| `GET /research-jobs/{id}/questions` | Read ordered questions, coverage, answers, cited findings, conflicts, gaps, and rationale | Owner of a completed job with a successful memo |
| `GET /research-jobs/{id}/questions/citations/{passage_id}` | Open an assessment's exact excerpt, filing provenance, and saved context | Passage in that completed job's assessment set |
| `GET /research-jobs/{id}/questions/citations/{passage_id}/tables` | Read the saved filing table layout for an assessment citation | Same ownership and completion requirements as the question citation |
| `GET /research-allowance` | Return total granted units, accepted-job consumption, and remaining allowance | Current account only |
| `GET /research-job-submissions/{submission_id}` | Reconcile an accepted submission after a lost response | Current account only; `404` for missing or foreign submissions |

### Submit a job

`POST /analyze` normally returns a queued job identity with `pending` status.
Send `ticker` and `prompt` as form fields, with uploads in multipart fields.
The ticker must be one to ten ASCII letters or digits; the server trims and
upper-cases it. Any other ticker returns `422` with a validation detail. This
checks format without verifying a listing. `prompt` is saved on the ResearchJob
but is not passed to the current assessment or memo writer. Research attachments are
stored separately and are not included in their evidence inputs.

### Submit custom research

`GET /research-jobs/defaults` returns `contract_version: "custom-research/v1"`,
`baseline_version`, ordered editable `questions`, all three `filing_counts`, and
active `limits`. The version identifies the complete resolved execution baseline.
The browser exposes ticker, question text, and filing counts only. Reset restores
the displayed defaults. Reload fetches current defaults and replaces the draft.
If operator limits are stricter than the current default Question Set, reduce
the draft to the displayed limits before submitting.

Send `custom_research` as a JSON form field to `POST /analyze`, alongside `ticker`:

```json
{
  "baseline_version": "<digest returned by the defaults endpoint>",
  "questions": [{"text": "How durable are customer renewals?"}],
  "filing_counts": {"10-K": 1, "10-Q": 1, "8-K": 1}
}
```

Preserve a default question's `default_question_id` when editing or retaining it.
New questions omit it. The server owns all other identifiers, categories,
queries, policies, versions, and digests. Unknown fields and duplicate or unknown
default references return `422`. Empty questions and invalid counts also fail
before charge or dispatch. Custom input cannot be combined with private YAML,
prompts, or attachments.

Submission loads one trusted baseline and builds a complete user-private
configuration through the existing trial admission boundary. Exact unchanged
default text preserves every curated query and filter. Edited and new questions
use their text directly with no stale guidance, keywords, or filters; enabled
keyword search derives its wording from that same text. Those questions search
all selected filing types. Counts select the latest available documents at the
saved submission cutoff. Fewer documents may exist, and selected years are not
guaranteed.

A fresh request against changed defaults returns `409` and asks the user to
reload and review defaults. It never combines settings from different baselines.
Accepted replay checks the exact original custom JSON before loading current
policies or limits, preserving the original job and snapshot. Subsequent edits,
operator limits, and default changes cannot rewrite that saved configuration.

### Allowance and response-loss replay

Every accepted ResearchJob consumes one unit of provisioned allowance, including
jobs that later fail. Missing or exhausted allowance returns `403` before job
creation, uploads, or dispatch. This applies to every account using submission;
trusted internal preparation and evaluation do not submit ResearchJobs.
`GET /research-allowance` returns `run_limit`, `runs_consumed`, and `remaining`.
Reads and worker redelivery consume no additional units. Operators can
[adjust allowance](../src/app/cli/README.md#adjust-research-allowance) explicitly.

Generate a UUID before submitting and send it as `Idempotency-Key`. Retain that
key until acceptance is known. Repeating the same owned key and exact input
returns the original job and charge without repeating uploads or dispatch.
Reusing a key with different input returns `409`. The fingerprint includes the
ticker, prompt, ordered attachment names and content hashes, uploaded
configuration bytes, exact custom JSON when present, and workflow. Replay uses
the original job's workflow pin and any configuration defaults saved at
acceptance. A rejected transaction retains no key or charge and can be retried.
Omitting the header creates a fresh server-generated identity, returned as
`submission_id`.

An acknowledgement includes `research_job_id`, `submission_id`, current `status`,
`accepted: true`, and `replayed`. Upload or queue failure after acceptance returns
this durable identity with its saved failure status, rather than a generic
rejection. `GET /research-job-submissions/{submission_id}` reconciles acceptance
without resending the original payload. An interrupted request can leave an
accepted job pending before dispatch; replay only recovers it and does not start
another delivery. A deliberate new attempt uses a fresh UUID and consumes another
unit. There are no automatic failure refunds. The
[frontend provider](../frontend/src/features/research-jobs/README.md#submission-recovery)
preserves unresolved identities across reload and same-owner reauthentication,
keeping reconciliation separate from an explicit new attempt.

Actionable submission rejections keep their HTTP status and JSON `detail` string
and also return a `Research-Rejection-Reason` response header.

| Status | Reason | Client action |
| --- | --- | --- |
| `403` | `allowance_exhausted` | Contact the operator for more allowance. |
| `403` | `origin_mismatch` | Open the research desk from its configured browser address. |
| `403` | `password_change_required` | Refresh the browser session and complete password replacement. |
| `409` | `stale_defaults` | Reload current defaults and review the custom draft. |
| `409` | `submission_identity_conflict` | Review owned research history before starting another request. |
| `503` | `submissions_paused` | Try again after the operator's release finishes. Nothing was charged. |

A paused service still replays an already accepted submission identity. It also
refuses memo resume requests and new SEC filing processing jobs with the same
status and reason.

For a rejected submission with an absent or unrecognised reason, display a generic
rejection. Preserve the pending identity when a lookup fails or acceptance is
otherwise unconfirmed.

### Wait for a result

New jobs pin `financial_memo/v2` before uploads or queue dispatch. The worker
automatically tries FMP alongside SEC. With `wait=true`, the caller waits up to
`task_timeout` independently of the worker's evidence deadlines.

| Outcome | Response |
| --- | --- |
| Successful completion | The same saved response as `GET /research-jobs/{id}/memo`. Financial evidence and charts appear when a Financial Analysis Set was selected. |
| Insufficient evidence | Job identity, ticker, `insufficient_evidence` status and the reason shown in job history. The memo endpoint returns `404`. |
| Filing preparation failure | `failed` status and, when known, the SEC accession and requested chunking policy. Question searches stop if a required filing lacks searchable chunks or embeddings. |
| Job needs a retired SEC parser | `failed` status and a message to submit a new job. The job saved a `sec_document` policy whose parser this release no longer runs. |
| Other terminal failure | Job identity, ticker, `failed` status, and a safe failure message |
| Wait timeout | `202` with `running` status. Poll the job rather than submitting it again. |

### Pin configuration before dispatch

Submission resolves and registers the supplied private YAML or SEC retrieval
champion and commits its permanent configuration reference with the ResearchJob
before upload and dispatch. Invalid defaults create no runnable job and queue
no work. Historical jobs keep their original workflow and configuration state;
unfinished legacy jobs require explicit migration or a new submission. See the
[configuration lifecycle](../src/app/services/research_jobs/sec_evidence/README.md#admit-new-input).

### Upload a private configuration

Supply private UTF-8 YAML as the multipart file field
`sec_retrieval_configuration`, separately from research attachments in `files`.
Include the complete inline Question Set; uploaded YAML cannot reference server
files. The resolved snapshot belongs to the authenticated user and is committed
before dispatch. Invalid YAML, policies, digests, references, or conflicting
configuration identity/version return `422` with a validation detail, create no
new job, and skip uploads and dispatch. Omitting the field selects the champion.

```bash
curl http://localhost:8000/analyze \
  -H "Authorization: Bearer $TOKEN" \
  -F 'ticker=AAPL' \
  -F 'sec_retrieval_configuration=@private.yaml;type=application/yaml' \
  -F 'files=@research.pdf'
```

The configuration controls supported SEC retrieval settings, while the ticker,
owner, filing selection, and submission-time filing cutoff remain application-owned.
Optional provenance is descriptive and requires no evaluation lookup. Queued
work and retries recover the database snapshot after the upload is consumed.

### Trial workload admission

`UserTable.is_trial` is the server-controlled entitlement. New and historical
accounts default to `true`; trial provisioning sets it explicitly. Only an
operator with database access may grant trusted access by setting it to `false`.
Registration, token requests, and submission payloads cannot grant that role.

Trials can change research questions and filing counts. They cannot submit
free-text `prompt` instructions or attachments. Every trial submission, including
complete multipart YAML, is checked against the versioned `champion-v6.yaml`
baseline before configuration registration or job creation. Technical policies
must match that baseline exactly, including chunking, embeddings, search methods,
fusion, and evidence-selection K. Query/result overrides are rejected.

Unchanged default questions retain their exact curated queries, filters, and
guidance. Editing a default's question text while keeping its original query
settings causes the server to replace those settings with one broad query.
New questions use the same broad policy: their own text, no stale filters or
guidance, and the application-owned result limit. The
[trial admission policy](../src/app/services/research_jobs/sec_evidence/admission.py)
owns construction and validation. The server assigns content-based configuration
identities so distinct valid edits can be submitted repeatedly.

| New trial work limit | Default | Environment setting |
| --- | --- | --- |
| Questions | 104 | `TRIAL_MAX_QUESTIONS` |
| Requested filings per form | Three | `TRIAL_MAX_FILINGS_PER_FORM` |
| Question or guidance characters | 4000 | `TRIAL_MAX_QUESTION_CHARACTERS` |
| Query/keyword characters | 4000 | `TRIAL_MAX_QUERY_CHARACTERS` |
| Configuration bytes, both upload and resolved snapshot | 1 MiB | `TRIAL_MAX_CONFIGURATION_BYTES` |

Configuration uploads have an additional fixed 4 MiB transport ceiling. The
configurable admission byte limit cannot exceed it. Keeping transport and new-work
limits separate allows accepted submission identities to replay after admission
limits are lowered. Invalid content returns `422`, creates no runnable work, and
performs no uploads or dispatch. Limits govern new admission only; reads, worker
recovery, and evaluation use saved or trusted settings without reapplying them.

The default scope requests one `10-K`, one `10-Q`, and one `8-K`. Trial YAML must
retain a nonempty bounded `latest_filings.per_form` mapping. Its counts narrow
retrieval after the Selected Filing Set is prepared. They also cap acquisition:
each form keeps at most its latest two filings, or the scope's count when that
is larger. They don't guarantee evidence from every filing.
See the [scope contract](../src/app/services/research_jobs/sec_evidence/README.md#pinned-retrieval-scope).

### Preparation and memo publication

Each new ResearchJob prepares one linked SEC Filing Processing Job using the
ResearchJob submission time as its filing cutoff. The worker selects evidence
after SEC publishes the Complete Assessment Set and financial preparation saves
a Financial Analysis Set or an unavailable outcome. If both sources lack usable
evidence, the job reaches `insufficient_evidence` before the writer starts.
Valid partial, insufficient-evidence, and conflicting-evidence assessments
allow preparation to finish. Assessment execution errors and failed or empty
SEC preparation fail the ResearchJob. Independently submitted SEC jobs remain
separate. Validated memo publication and job completion commit together.
Exhausted writer failure fails the job under its current claim.

```text
register or obtain token
  -> POST /analyze
  -> GET /research-jobs (poll durable job status)
  -> GET /research-jobs/{id}/memo (saved successful result)
```

## Response boundaries

### Resume an interrupted memo

When a worker records that memo selection failed, the owned job in
`GET /research-jobs` includes `memo_recovery` with an `interrupted` status and
a reason. Its status becomes `queued` after the owner explicitly requests
recovery. A delivery still waiting after five minutes reports `delayed`.
A worker with a live memo claim reports the usual running job. Recovery becomes
available when a resumed writer's claim expires. An expired first claim or
saved cancellation also reports `interrupted`. Only `financial_memo/v2` jobs
report or accept memo recovery. Status reads never dispatch work.

Send `POST /research-jobs/{id}/memo/resume` with no body. Browser sessions use
the same-origin check for mutations. The endpoint returns `202` and the original
`research_job_id` when a recovery is queued, including a repeat request during
the reservation. An unknown or foreign job returns `404`. An owned job without
an eligible interruption, including any terminal job, returns `409`. A queue failure returns `503` and
leaves the job available to resume.

Recovery uses the original assessment publication, financial outcome, and
allowance charge. A filings-only memo continues with SEC evidence even if the
provider becomes available. Read the result from the original job's memo endpoint.

### Saved memo and SEC citations

The memo response preserves the saved `research_memo` Markdown, inline
`[[passage:<uuid>]]` markers, `assumptions`, and `ranked_research_backlog` order.
It includes `memo_id`, `research_job_id`, `ticker`, `assessment_set_id`,
`assessment_batch_id`, `created_at`, and `completed_at`. Its `cited_passages`
contain only referenced passages with their owning assessment identities, exact
excerpts, Unicode ranges, full stored chunk context, and authoritative filing
and chunk provenance. These come from the validated saved result rather than
model-authored source metadata.

The [browser memo reader](../frontend/src/features/memo-viewer/README.md) turns
saved passage and financial markers into evidence controls across the memo,
assumptions, and backlog. Its panel uses only this response, with no additional
evidence request, allowance charge, acquisition, or model call. Code examples,
raw HTML, and unrecognised references remain inactive. SEC context highlighting
uses the saved Unicode code-point ranges. Financial values retain their saved
units and explicit unavailable fields.

### Financial evidence and historical responses

Financial memo responses additionally return `cited_financial_evidence` in saved
first-reference order and `financial_analysis`, the complete selected Financial
Analysis Set. The latter includes every peer metric, median contributor and
exclusion, calculation and input, coverage gap, and original source timestamp.
References resolve from the validated saved input; reads do not acquire data or
recalculate results. When the writer selected charts, `charts` contains their
captions, series and points. Each point links to a record in
`cited_financial_evidence`. Sources cited only by a chart follow the prose
citations. A standalone `[[chart:<id>]]` in the Markdown locates each chart.
Historical SEC-only responses retain their original shape and source metadata.

Each chart includes a `display_unit` shared by its series. Each cited financial
reference includes `display_units`, keyed first by the raw unit and then by the
metric or formula ID. A raw `fraction` with value `2` displays as `2×` for
`liquidity.current_ratio.v1` and as `200%` for `net_income.margin.v1`. The API
derives these fields from the saved data on read and preserves the raw values
and units.

### Coverage gaps

Optional provider gaps remain visible in that comparison. A quarterly-only job
can return a successful memo without subject TTM coverage; the missing metrics
cannot support a subject premium or discount. See the
[reviewed response example](financial-memo-reviewed-example.md) for reported
figures, calculation inputs, peer median contributors and explicit limitations.

### Ownership and missing results

The citation table endpoint returns complete, verified tables in chunk order.
Its cell offsets use the same Unicode coordinate space as the cited passage.
An empty list means the browser can display the saved text. The endpoint
checks access on every request. Each API worker can read and parse one saved
filing at a time and reuses recent verified layouts for the same chunk.

`GET /research-jobs/{id}/memo` authenticates and checks ownership without invoking
a model or changing job state. A saved successful memo remains readable while
the job is running, after completion, or after a later failure on a historical job. Missing
jobs, foreign-user jobs, and owned jobs without a saved successful memo all
return `404` with `{"detail": "Research job result not found"}`. A pending or
failed memo attempt exposes no execution diagnostics through this endpoint.
Waiting returns the saved memo output without regenerating it.

### Schema and route ownership

Each response schema lives with the module that produces it. Routes, request
parsing, and transport-specific status codes belong in the
[ResearchJob](../src/app/api/endpoints/research_jobs.py) and
[SEC](../src/app/api/endpoints/sec.py) endpoint modules;
[main.py](../src/main.py) composes their routers. Routes call services, not
repositories. [auth.py](../src/app/api/auth.py) owns cookies, origin checks,
bearer tokens, authentication dependencies and their status codes. The
[accounts service](../src/app/services/accounts.py) owns password hashing,
logins, browser sessions, registration and password changes; each change
commits its own transaction.

[ResearchJob reports](../src/app/services/research_jobs/reports.py) answer an
owner's questions about their research: job history, submission
acknowledgements, outcomes, saved memos and their sources, and the remaining
allowance. A report checks job ownership, combines several repositories, and
returns a response schema it defines. It never commits.
Reports also choose the message an owner reads for each unsuccessful outcome. Routes map a missing result to `404` and set the status
code, including the `202` still-running response.

[ResearchJob submissions](../src/app/services/research_jobs/submissions.py) change an
owner's research: they submit a job or resume an interrupted memo. Each request
commits before it queues worker delivery, and routes map its named errors to
status codes. A failed submission dispatch fails the accepted job and returns
it. A failed resume dispatch clears the reservation so the owner can retry.

Routes read saved state, such as the research allowance, saved questions, and
citations, through [reports](../src/app/services/research_jobs/reports.py).
It validates the saved snapshots that the repositories return. After a route
authorises a citation, the
[filing table reader](../src/app/api/filing_tables.py) reads its tables from the
saved filing.

## When changing the API

Keep ownership checks at the route/repository boundary and keep response models
free of persistence models. Update the relevant API tests alongside a route or
schema change: [analysis API tests](../tests/api/test_api.py) and
[authentication tests](../tests/api/test_auth.py).
