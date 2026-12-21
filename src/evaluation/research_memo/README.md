# Research memo evaluation

These commands measure the [memo writer](../../app/services/research_jobs/research_memo/README.md)
against saved ResearchJob inputs without changing the saved run.

| Module | Owns |
| --- | --- |
| [run.py](run.py) | The command: `run` evaluates a saved run, and `review`, `gateway` and `recover` record what follows a live trial. |
| [evaluate.py](evaluate.py) | Preflight, the live trial and its recovery: reserves the report path, saves the report, and records the attempt. |
| [inputs.py](inputs.py) | Reads the owned saved run and the SEC evidence its writer request cites. |
| [experimental_runner.py](experimental_runner.py) | Renders and measures the writer request offline, and sends it once for a live trial. |
| [report.py](report.py) | `MemoEvaluationReport`, the report that the runner fills, the command saves, and the store records. |
| [evaluation_store.py](evaluation_store.py) | Attempt and review rows in Postgres, and their content-addressed private artifacts. |
| [draft_citations.py](draft_citations.py) | Indexes and counts the citation markers in a submitted draft, including a rejected one. |
| [records.py](records.py) | The review and gateway record schemas that `review` and `gateway` accept. |

## Evaluate a saved memo input

Use `just memo-writer-eval` to render the request that the current writer
sends for an owned, saved span financial or filings-only memo run. The command
reads the run's saved policy, input and span selections from the application
database, then calls `run_memo_writer` with that policy's route and limits.
Each saved run pins one of the prompt versions in
[`MemoPromptVersion`](../../app/services/research_jobs/research_memo/configuration.py);
reading a run that pins any other version fails.

Run the synthetic request and citation checks without a database or gateway:

```shell
uv run pytest -q tests/services/test_memo_experimental_runner.py
```

To exercise the owned database read and report writer together, use the
synthetic PostgreSQL case. It requires Docker and makes zero provider calls.

```shell
uv run pytest -q tests/database/test_memo_evaluation_preflight.py
```

For a saved run, load the normal [application configuration](../../../docs/runtime-configuration.md#local-setup-prerequisites)
and set the three identifiers from that run. Preflight measures
the rendered request and writes a JSON report without contacting the gateway.

```shell
just memo-writer-eval --job-id "$job_id" --user-id "$user_id" --run-id "$run_id" --output .scratch/memo-preflight.json
```

To run a live trial, supply `--live` and a fresh output path. The command
repeats preflight, then sends that request once, with zero retries. It closes its database session before invoking the
writer. The report records the draft or failure, usage, and validation for
subsequent claim review. Keep reports with the private evaluation data.

Each invocation reserves its report path before dispatch. An existing report
prevents a second invocation at that path. If the report still says
`started`, inspect the gateway history before attempting another live call.
The experiment leaves the saved ResearchJob and memo publication untouched.

### Inspect a memo evaluation by attempt ID

Apply the Alembic migration and configure the application's private object storage
before a live evaluation. The command prints its evaluation attempt UUID and
writes it to the local JSON report. Pass a previous evaluation attempt to
`--baseline-id` for a comparison or `--retry-of` for a retry. Offline preflight
remains available without creating a live attempt.

In application Postgres, look up the attempt in `memo_evaluation_attempts` by
`id` and its reviews in `memo_evaluation_reviews` by `attempt_id`. The
attempt's `source_run_id` is the saved memo run it evaluated. Use it to find
other attempts on the same saved memo input.

The report and submitted draft remain available in private object storage when
the validator rejects a draft. Inspect each object's key and SHA-256 in
`artifacts`.

### Recover an unfinished attempt

A live trial writes its local JSON report before it records the result in
Postgres. A dispatch interrupted before a result is available keeps its
reservation and request checkpoint, and the report still says `started`. If
the local report holds a terminal result instead, record it without a model
call:

```shell
just memo-writer-record recover --attempt-id "$attempt_id" --user-id "$user_id" --file .scratch/memo-live.json
```

Recovery records the report file's modification time as the attempt's finish
time. Keep the file's original modification time, for example by copying it
with `cp -p`. Recovering the same report again changes nothing. A report that
differs from the recorded result fails.

### Record reviews and gateway spend

Use `review` to grade the attempt's retained draft. Supply a JSON record with
the method, scope, rubric version, reviewer attribution and named scores. Each
score has a numerator and denominator, a qualitative outcome or an unavailable
reason. Optional: pass a private ledger file with `--ledger PATH`.

```shell
just memo-writer-record review --attempt-id "$attempt_id" --review-id "$review_id" --draft-digest "$draft_digest" --file review.json
```

Take `--draft-digest` from the attempt's `draft_digest` column. Stored review
artifacts are checked against the source and their SHA-256. A new review ID
preserves prior grades.

Use `gateway` to attach a JSON spend-log record. Match the response ID or the
LiteLLM call ID sent at dispatch. Historical timeouts require recorded linkage
evidence.

```shell
just memo-writer-record gateway --attempt-id "$attempt_id" --file spend.json
```

See the [record types](records.py) for the accepted fields.
