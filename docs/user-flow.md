# End-to-end user flow

Use this guide to submit a ticker, check progress and read the Research Memo.
The [API guide](api.md) defines the requests and responses. Use the
[architecture guide](README.md) to find the code for a change.

## 1. Configure and start the system

Follow the root [README](../README.md#how-to-run) to set up and start the system.
The [runtime prerequisites](runtime-configuration.md#local-setup-prerequisites)
explain the required settings. Both the API and the Taskiq worker must run for
an analysis to complete.

The API runs at `http://localhost:8000`. Open `/docs` to view and try the endpoints.

## 2. Create an account and authenticate

Obtain credentials from the operator. Send your username and password to
`POST /auth/token` to get a bearer token. Include this token in later requests.

For local development only, `PUBLIC_REGISTRATION_ENABLED=true` enables
`POST /auth/register`. Registration uses JSON; token exchange uses form fields:

```bash
curl http://localhost:8000/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"username":"research_user","email":"researcher@example.com","password":"replace-with-your-password"}'

curl http://localhost:8000/auth/token \
  -d 'username=research_user' \
  --data-urlencode 'password=replace-with-your-password'
```

Copy the returned `access_token` into a variable for the examples below:

```bash
TOKEN='paste-your-access-token'
```

If you received a temporary password for the closed beta, change it with
`POST /trial/change_password` before you use the other application endpoints.
Operators can create these accounts with the
[trial provisioning command](../src/app/cli/README.md#provision-a-trial-account).

If you forget your password, contact the operator. The
[account reset command](../src/app/cli/README.md#reset-an-existing-account-password)
issues temporary credentials and revokes previous logins. Sign in again and
change that temporary password. Your saved research and allowance stay with
the same account.

Browsers instead use `POST /auth/session` over HTTPS, then send the protected
cookie automatically. `GET /auth/session` recovers identity after reload and
`DELETE /auth/session` logs out. Follow the
[origin requirements](api.md#browser-credentials-and-origin-checks) for browser
mutations. Sessions expire 24 hours after login without cancelling saved jobs.

The [frontend](../frontend/README.md) provides this browser flow through
`/sign-in`, `/change-password`, and `/workspace`. A temporary-password account
must complete password replacement before history loads. Reload restores the
session, while sign-out and expiry clear private content. The workspace shows
remaining allowance and generates default research from a ticker. For custom
research, review the loaded questions and filing counts before submitting. Open
a history entry to follow saved status or read the memo, assumptions, and ranked Research
Backlog. Checking progress and reading saved research consume no allowance.

If a submission response is lost, the browser retains its account-scoped identity
and exact input. It checks acceptance before permitting another submission, even
after refresh or same-owner reauthentication. An explicit retry reuses that
identity. **Try again** on a failed accepted job instead starts a fresh job and
uses another allowance.

While the operator releases a new version, new submissions are refused with a
message to try again in a few minutes. A refused submission uses no allowance,
and accepted jobs keep running.

Open a citation control to inspect saved SEC excerpts and context or financial
observations and calculation inputs. Reading evidence uses no allowance.
Close the panel or press Escape to return to the opening citation.

When a memo includes a chart, expand **Values and sources** beneath the figure
to see the exact figures by fiscal period. Select a value to open its financial
evidence in the same panel.

## 3. Submit an analysis

Send `POST /analyze` with a ticker as a form field. The API checks its format
and creates a ResearchJob for your account:

```bash
curl http://localhost:8000/analyze \
  -H "Authorization: Bearer $TOKEN" \
  -F 'ticker=AAPL'
```

Optional `prompt` text is saved with the job but does not guide the current
assessment or memo writer. Attachments in `files` are stored separately;
[step 7](#7-understand-files-and-evidence) explains their evidence boundary.
Trial accounts can edit only questions and filing counts; prompts and attachments
return `422`. See the [trial limits](api.md#trial-workload-admission).

The submission follows this sequence:

```text
POST /analyze
  -> save the job, workflow and SEC retrieval settings
  -> store attachments and queue the job ID
  -> return the job ID and pending status
```

The worker runs the analysis in [step 5](#5-follow-the-analysis-lifecycle).
To wait for the result in the same request, use `wait=true`:

| Outcome | Response |
| --- | --- |
| Analysis completes | The saved memo, as returned by `GET /research-jobs/{id}/memo` |
| Evidence is insufficient | Job identity, `insufficient_evidence` status and the reason shown in job history |
| A required filing cannot be prepared for search | `failed` status. Job history identifies the affected accession and requested chunking policy when available. |
| Job fails for another reason | Job identity and `failed` status |
| The configured wait time expires | `202` with `running` status. Check `GET /research-jobs` for progress. Do not submit the same request again. |

Each new job uses `financial_memo/v2`. It keeps a permanent reference to its
saved SEC retrieval settings. The default settings come from the **champion**
YAML file. The API saves a full copy, so later changes affect only new jobs.
If the default settings are invalid, the API creates no job and queues no work.

To use private settings, upload a UTF-8 YAML file in `sec_retrieval_configuration`.
Include all questions and their retrieval instructions in the file as a complete
Question Set. These settings are private to your account and do not change the
champion. Invalid private YAML returns `422` before the API stores attachments
or queues work. See the [API guide](api.md#researchjob-endpoints) for a curl example.

Older jobs keep their original workflow and settings, including when you
replay a submission with the same idempotency key. If a workflow is no longer
supported, migrate the job explicitly or submit a new one. Jobs created before
the system saved retrieval settings remain unconfigured. Completed and failed
jobs stay available. Running an unconfigured pending or running job fails with
a configuration error. Submit a new job to use the champion.

## 4. Prepare SEC filing evidence independently

You can prepare SEC evidence without starting an analysis. To store only the
raw primary documents, send `POST /sec-filings/ingest`. Use JSON with `ticker`
and an optional `as_of` date and time. The request waits for ingestion to finish.
It starts no processing or research job. The response lists each document's
CIK, accession number, name and SHA-256, plus the policy used to select the filings.
Both standalone submission routes in this section require an operator-trusted
account. Trial accounts use the linked preparation performed by a ResearchJob.

To also prepare text chunks and embeddings for search, send
`POST /sec-filing-processing-jobs` with a JSON `ticker`. The response is `202`
with a job ID for your account. Check `GET /sec-filing-processing-jobs/{id}`
for progress. It returns counts of selected and processed documents, chunks
and embeddings. It also returns the status and a short error description if
processing failed. Check `parse_reviews` for filings whose contents list
multiple Items while the parser recovered only one section. A completed job
can have review findings. Each finding names the accession and chunking policy.

The database keeps the result after the Taskiq result expires. Repeated
submissions create separate jobs. These jobs can reuse the same filing
documents, chunks and embeddings because the saved evidence cannot change.

The API saves the champion's chunking and embedding settings before it queues
the job. The worker uses these saved settings even if the champion file changes
or is removed.

## 5. Follow the analysis lifecycle

```text
pending -> running -> completed
                   |-> insufficient_evidence
                   \-> failed
```

The worker saves an assessment for each SEC question and automatically tries
Financial Modeling Prep (FMP) in parallel. Financial preparation has a saved
deadline per attempt, 120 seconds by default. SEC questions retain their saved
execution limits. The optional API wait uses its own timeout.

The writer uses the evidence selected after both branches finish. It lists
assumptions and ranks unanswered questions in the Research Backlog. The system
checks the output and citations, then saves the memo and marks the job complete
in one transaction.

| Saved evidence | Result |
| --- | --- |
| Cited Passages and a Financial Analysis Set | The memo uses both sources. |
| Cited Passages and a recorded FMP gap | The filings-only memo cites SEC evidence, including numerical facts found in the filings. |
| Financial Analysis Set and no Cited Passages | The memo opens with the reporting periods used and explains the SEC citation gap. |
| Recorded FMP gap and no Cited Passages | History shows **Insufficient evidence** with a reason. The job uses one allowance unit and offers no **Open memo** action. |

Quarterly financial data can support a memo when annual coverage is unavailable.
The memo reports gaps in optional peer and trailing twelve months (TTM) data.
Relative Valuation requires a comparable trading multiple for the subject and
at least one named peer. A median requires at least three eligible peers.
Missing supported filings still fails SEC preparation. The worker runs only
`financial_memo/v2` jobs. An unfinished job pinned to another workflow fails
when it starts and offers no **Resume memo** action. Saved
`financial_memo/v1` memos stay readable.

If preparation fails, the worker cancels the other preparation task and waits
for it to stop. The job shows an SEC failure message only when SEC preparation
raised the error. If the memo writer's one request fails, the job fails.
Only the worker that still owns the attempt can record this outcome.
Cancellation stops the current work but keeps saved results for recovery.

When the worker records a recoverable interruption, the job page shows
**Interrupted** and offers **Resume memo**. This action uses the original
evidence selection, job page, and allowance charge. The status changes to
**Queued** while a worker picks up the request. After five minutes, **Queue
delayed** lets you keep waiting or queue the memo again. If a resumed writer
stops, **Resume memo** becomes available when its claim expires. The history
and job page show the same status.

If the queue sends the same job again, the worker reuses saved results and the
original settings. The
[memo claim rules](database-design.md#claims-and-attempt-history)
explain how workers wait for active attempts and resume expired attempts.
They also cover cancellation and checks that prevent an old worker from changing
a newer attempt. See [data-engineering pipelines](data-engineering-pipelines.md)
for preparation, its separate short database sessions and its saved evidence sets.

## 6. Retrieve results

Use `GET /research-jobs` to list your jobs and check their status.
Use `GET /research-jobs/{id}/memo` to read a saved successful memo.

Copy `research_job_id` from the submission response, then list jobs or read
the result:

```bash
JOB_ID='paste-your-research-job-id'
curl http://localhost:8000/research-jobs \
  -H "Authorization: Bearer $TOKEN"
curl "http://localhost:8000/research-jobs/$JOB_ID/memo" \
  -H "Authorization: Bearer $TOKEN"
```

The response includes the exact saved Markdown, assumptions, ranked Research
Backlog and citations. Financial memos also include the full selected Financial
Analysis Set with its original source times. The
[API response guide](api.md#response-boundaries) describes the saved analysis,
citation records and metadata.

Reading a memo does not start generation. A saved successful memo remains
readable during a job, after completion or after failure. Filings-only memos
omit the financial fields.

If no successful memo is saved, the endpoint returns `404` with
`{"detail": "Research job result not found"}`. Missing jobs and jobs owned by
another user return the same response. This endpoint does not return diagnostics
for pending or failed memo attempts.

The [reviewed synthetic example](financial-memo-reviewed-example.md) separates
reported figures, calculations and interpretation. It shows the limits of
quarterly-only data when the subject company has no TTM data.

## 7. Understand files and evidence

The API stores attachments when you submit a job. An upload does not
automatically become an SEC filing or input to an agent.

The SEC adapter gets filing documents separately. Jobs can reuse these
documents because their saved content cannot change. The system keeps the full
evidence packet and assessment set with stable IDs. Reads check job ownership
and use the job's saved settings to recover its evidence. The
[SEC evidence guide](../src/app/services/research_jobs/sec_evidence/README.md)
explains how evidence is saved and accessed.

See the [API guide](api.md) for access checks, response fields and errors.
See [runtime and configuration](runtime-configuration.md) for settings and
troubleshooting.
