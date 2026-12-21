# Local API and account helpers

This package provides a Click command-line interface (CLI) for submitting
analyses, viewing local response files, and managing invited accounts.
[main.py](main.py) owns the commands. Run them from the repository root with
the configured application environment and installed dependencies.

## Submit an analysis

Start the API and worker using the root [setup guide](../../../README.md#how-to-run),
then obtain a bearer token using the [authentication flow](../../../docs/user-flow.md#2-create-an-account-and-authenticate).
Tokens issued before the browser-session migration require a fresh login.
Operator credential revocation also requires a new `/auth/token` exchange;
changing a temporary reset password does not reactivate old tokens. Browser
cookies and the CLI bearer contract coexist as described in
[authentication](../../../docs/api.md#revocation-and-bearer-compatibility).

Pass the token through `ACCESS_TOKEN` or `--access-token`:

```bash
PYTHONPATH=src uv run python -m app.cli.main analyze \
  --ticker AAPL --access-token "$TOKEN" --wait
```

Optional. Set `--url` to use an API address other than `http://localhost:8000`.
`--prompt` forwards the saved prompt field, whose current limits are described
in the [API contract](../../../docs/api.md#researchjob-endpoints).
Trial accounts cannot use `--prompt`; they can submit the default question set
or use the API's bounded question and filing-count edits.
The CLI does not upload attachments or private retrieval configurations.
New submissions use the API's `financial_memo/v2` workflow, which tries FMP
alongside SEC assessment.

The command prints a submission UUID before sending the request. After a lost
response, repeat the same command with `--submission-id <uuid>` to recover that
accepted job with its original workflow and no additional charge. A deliberate
new attempt omits this option
to generate a fresh identity. Accounts require provisioned allowance, and accepted
failures remain charged. See the [API replay contract](../../../docs/api.md#allowance-and-response-loss-replay).

The command saves HTTP `200` JSON responses under `reports/` relative to the
current directory. A saved response may be a memo, a pending acknowledgement
when `--wait` is omitted, or a terminal job status. Check its `status` or memo
fields before treating it as a completed result. A `202` response is printed
without saving a report. Follow the [result retrieval flow](../../../docs/user-flow.md#6-retrieve-results)
to read the eventual memo.

To display the latest saved response for a ticker:

```bash
PYTHONPATH=src uv run python -m app.cli.main view-reports --ticker AAPL --last
```

Omit `--last` for an interactive file selector. These commands read local files.
they do not refresh job status from the API.

## Record an older memo interruption

For a job that still shows **Running** after an older worker failed, first
verify from the logs that the worker for that exact job exited before selecting
the memo. Record the interruption from a trusted application environment.

```bash
PYTHONPATH=src uv run python -m app.cli.main record-memo-interruption \
  --job-id "$RESEARCH_JOB_ID" --verified-worker-failure
```

The command requires a running `financial_memo/v2` job with one saved Complete
Assessment Set and a final financial outcome. A filings-only job also needs a
Cited Passage in that set. The command can also record a selected writer that
was cancelled or whose claim expired. The owner can then
choose **Resume memo** from the original job page.

## Provision a trial account

Apply database migrations using the root setup guide before provisioning.
This trusted command accesses the database directly and requires no running API:

```bash
PYTHONPATH=src uv run python -m app.cli.main provision-trial-user
```

The [accounts service](../services/accounts.py) commits the account
and its initial quota together. The CLI prints the username and temporary
password once. Deliver those credentials securely. The recipient authenticates
and calls `POST /trial/change_password` before using application endpoints.

The separate `init-db` development helper runs `alembic upgrade head` with the
repository's `alembic.ini`, so run it from the repository root. It then creates
a `default_user` with a generated password and writes the user's ID to
`.test_user_id`. It does not issue a bearer token.
This new local development account is explicitly trusted; it is separate from
trial provisioning and does not change existing users' entitlements.
Use registration or trial provisioning for an account you can authenticate.

## Reset an existing account password

After verifying the user's identity through your trusted support process, issue
new temporary credentials with direct database access:

```bash
PYTHONPATH=src uv run python -m app.cli.main reset-user-password \
  --username trial_example
```

The command selects an existing account and prints its temporary password once,
after the reset transaction commits. Deliver it securely. There is no public
password-reset endpoint or email recovery service. An unknown username returns
an error without creating or changing an account.

The reset atomically updates the password hash, requires a password change, and
revokes all previous browser sessions and bearer tokens. The user signs in with
the temporary password, then calls `POST /trial/change_password` before using
the application. Old credentials remain invalid after that change.

The account keeps its ID, research history, saved memos, allowance, activity
state, and trial entitlement. Resetting an inactive account does not reactivate
it. The command stores no plaintext password and logs no credentials. Database
failure prints no temporary credentials; check access and repeat the command
if usable output was not received.

## Adjust research allowance

Use trusted database access to grant or restore units after checking the account
and its saved jobs. This command creates no public adjustment endpoint:

```bash
PYTHONPATH=src uv run python -m app.cli.main adjust-research-allowance \
  --username trial_example --delta 1 \
  --reason 'Restore an accepted failed pilot attempt' --operator operator_name
```

The command records the signed adjustment, reason, and operator identity, then
prints granted, consumed, and remaining units. Positive adjustments restore
available units without erasing accepted jobs or their charges. Negative
adjustments reduce total granted units and cannot make that total negative.
The same lock serialises concurrent submissions and adjustments. There is no
automatic refund for failed work. An account without a quota can receive its
initial allowance through this command.

## Pause research submissions

A release pauses new ResearchJobs and SEC filing processing jobs, then waits
until accepted ones finish.
[`deploy/release.sh`](../../../deploy/README.md#update-an-existing-stack) runs
these commands for you; run them yourself only for manual maintenance. In
production, prefix each with the
[deployment bundle's](../../../deploy/README.md#build-and-start) `docker compose
... exec -T api`:

```bash
python -m app.cli.main pause-research-submissions \
  --reason 'Database maintenance' --operator operator_name
python -m app.cli.main research-submission-status
python -m app.cli.main wait-for-idle-research --timeout 1800
python -m app.cli.main resume-research-submissions --operator operator_name
```

While paused, the API refuses new submissions, memo resumes, and SEC filing
processing jobs with `503` and reason `submissions_paused`, without charging
allowance. Replays of accepted submissions and running jobs continue.

`research-submission-status` lists active ResearchJobs: every `pending` or
`running` job except an interrupted memo with no queued resume. Such a memo has
no work to interrupt. It also lists standalone SEC filing processing jobs in
`pending` or `running`. `wait-for-idle-research` exits non-zero and lists active
jobs if any remain after the timeout. A job stuck in `pending` or `running`
without a recorded interruption blocks it until you resolve that job.

Nothing reclaims a SEC filing processing job whose worker exited, so it stays
`running`. A standalone job blocks the drain itself. A ResearchJob's own job
keeps that ResearchJob `running`, because its redelivery waits for the SEC job
to finish. Queue redelivery alone doesn't prove the worker exited, because a
healthy long-running job can also be redelivered. Check the worker logs for
that exact job, then fail it:

```bash
python -m app.cli.main fail-sec-processing-job \
  --job-id "$SEC_JOB_ID" --verified-worker-failure
```

The command fails only a `running` job. A standalone job's owner sees a failure
that asks them to submit a new job. For a ResearchJob's own job, the command
also fails the ResearchJob in the same transaction. Its user sees "The worker
preparing SEC evidence stopped before it finished. Start a new research job."
A new job reuses completed shared evidence. The drain then stops waiting for
both records.
