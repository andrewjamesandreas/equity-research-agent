# Research memo

This stage writes a ResearchJob's Research Memo from the Complete Assessment
Set and, when there is one, the Financial Analysis Set. One model request
writes the memo, the stage checks every citation, and it saves the memo in the
same transaction that completes the job. Writing only from saved, checked
evidence keeps each claim in the memo traceable to its source.

## Where it fits

```text
question_assessment + financial_evidence -> research_memo -> completed or failed job
```

- Takes: the Complete Assessment Set, and the Financial Analysis Set ID when
  there is one.
- Produces: a saved memo run, and the job's final status.
- Called by: `run_full_pipeline` and `resume_saved_memo` in
  [pipeline.py](../pipeline.py). The pipeline skips this stage, and the job
  ends `insufficient_evidence`, when there is neither a Financial Analysis Set
  nor a Cited Passage.
- Entry point: `delivery.deliver(assessment_set, financial_analysis_set_id,
  *, session_factory)` for a new memo, and `delivery.resume(research_job_id,
  token, *, session_factory)` after an interruption. Calling either again is
  safe: a saved memo is returned without a model call.
- The [ResearchJob guide](../README.md#a-jobs-life) shows where the stage runs.

## How it works

1. [delivery.py](delivery.py) picks the financial writer when there is a
   Financial Analysis Set, and the filings-only writer otherwise.
2. [runner.py](runner.py) claims the job's memo run, creating it on first
   use: one row per job that pins the input and configuration.
3. [request.py](request.py) gathers the SEC excerpts and the financial
   figures. Each excerpt gets a short label, such as `Q1.E3-S2`: question 1,
   passage `E3`, span 2.
4. `write_memo` in [writer.py](writer.py) sends one request, with no retries,
   and receives the memo.
5. The writer replaces each `[[passage:Q1.E3-S2]]` label with the Cited
   Passage's ID and rejects unknown labels. It checks every `[[passage:…]]`
   and `[[financial:…]]` marker against the evidence this run may cite, turns
   `[[chart:…]]` markers into charts, and adds coverage notes: sentences on
   which periods and evidence the memo used or lacked.
6. Under the same claim, the runner saves the output, the attempt, and the
   job's `completed` status in one transaction, or saves a failure.

The checks confirm structure and citations. They don't judge whether the memo
is accurate or complete.

### Prompt versions

Each run saves its prompt version and the full prompt text.

| Version | Used for |
| --- | --- |
| `financial-memo/v8` | New runs with a Financial Analysis Set (`EVIDENCE_COVERAGE_PROMPT_VERSION`) |
| `filings-only-memo/v1` | New runs without one (`FILINGS_ONLY_PROMPT_VERSION`) |
| `financial-memo/v7` | Saved runs only; kept so they can be recovered and read |

`FINANCIAL_MEMO_PROMPTS` in [configuration_defaults.py](configuration_defaults.py)
pins each prompt file in [`src/app/agents/prompts/`](../../../agents/prompts/)
to the SHA-256 hash of its text; get it with `shasum -a 256 <file>`. Editing a
registered file makes new runs fail.

### Limits

`initial_financial_configuration` in
[configuration_defaults.py](configuration_defaults.py) sets each new run's
limits: one request, no retries, a 600-second timeout, 500,000 input tokens,
4 MiB of input, and 256 KiB of output; output tokens come from `memo_writer`.
Nothing shortens the evidence, so too large an input fails as
`input_too_large`.

## What it saves

| Table | Repository | Holds |
| --- | --- | --- |
| `gold_research_memo_runs` | [`ResearchMemoRepository`](../../../../database/crud/research_memo/research_memos.py) | One run per job: pinned input and configuration, the claim, and the saved memo or failure |
| `gold_research_memo_attempts` | [`ResearchMemoRepository`](../../../../database/crud/research_memo/research_memos.py) | Each attempt's timing, usage, and failure |
| `gold_research_memo_interruptions` | [`MemoInterruptionRepository`](../../../../database/crud/research_memo/memo_interruptions.py) | Evidence and resume state for an interrupted memo |

The [database guide](../../../../../docs/database-design.md#memo-persistence)
covers runs, claims, and attempt history.

## When it fails

The job shows `failed` with cause `memo_failed`. The reason is in
`gold_research_memo_runs.failure_snapshot`, whose `failure_type` is one of
`MemoFailureType` in [runs.py](runs.py), such as `invalid_output`, `timeout`,
or `input_too_large`.

If the stage fails before it claims the run, the job isn't failed. It saves
an interruption instead, whose `reason` is one of `InterruptionReason` in the
[interruption repository](../../../../database/crud/research_memo/memo_interruptions.py),
and the owner sees **Resume memo**.

## Common changes

| Change | Where |
| --- | --- |
| Model or reasoning level | `memo_writer` in `AGENT_REGISTRY` in [agent settings](../../../agents/settings.py); names resolve through `litellm_config.yaml`. It must stay an OpenAI Responses model with reasoning on. See [investment agents](../../../../../docs/investment-agents.md). New jobs only. |
| Prompt text | Add new prompt files, register a version with their hashes in `FINANCIAL_MEMO_PROMPTS` and the `MemoPromptVersion` type in [configuration.py](configuration.py), then point `EVIDENCE_COVERAGE_PROMPT_VERSION` at it, or `FILINGS_ONLY_PROMPT_VERSION` for the filings-only writer. Keep the old files. New jobs only. |
| Limits | `initial_financial_configuration` in [configuration_defaults.py](configuration_defaults.py). New jobs only. |
| What the model sees | [request.py](request.py), and `writer_content` on each input in [inputs.py](inputs.py) |
| Add a memo writer | Add it to `MemoWriter` and give it an input that implements `MemoInput` in [inputs.py](inputs.py). Map its input version in [configuration.py](configuration.py), its workflow rule in the [memo repository](../../../../database/crud/research_memo/research_memos.py), and its response schema in [reports.py](../reports.py). Register its prompt and default configuration in [configuration_defaults.py](configuration_defaults.py), and choose when new runs use it in `_new_run_writer` in [delivery.py](delivery.py). `just typecheck` names each `match` on the writer that lacks it, and a test names each table missing its row. |
| Add or rename a memo section | Section headings come from the prompt files, so follow the prompt-text row. [evidence_coverage.py](evidence_coverage.py) checks the Relative Valuation and Supporting notes headings. New jobs only. |
| An output field or citation rule | [output.py](output.py), and `MemoPublication` in [runs.py](runs.py). A saved memo must match `ResearchMemoOutput` exactly when read, so changing a field breaks every saved memo. |
| Charts or coverage notes | [charts.py](charts.py) or [evidence_coverage.py](evidence_coverage.py) |

To try a change on a saved memo input, use `just memo-writer-eval` and the
[memo evaluation guide](../../../../evaluation/research_memo/README.md).

## Files

| Module | What it does | Public |
| --- | --- | --- |
| [delivery.py](delivery.py) | Entry point. Writes or resumes the memo, and saves an interruption on an early failure. | Yes |
| [runner.py](runner.py) | Claims the run, calls the writer, and saves the outcome. | No |
| [writer.py](writer.py) | Sends the model request and checks the output. | No |
| [request.py](request.py), [execution_limits.py](execution_limits.py) | Build what the model sees, map labels to passage IDs, and enforce the input and request limits. | No |
| [configuration.py](configuration.py), [configuration_defaults.py](configuration_defaults.py) | `MemoConfiguration`, the settings saved with each run; prompt versions and a new run's defaults. | No |
| [inputs.py](inputs.py) | `MemoWriter`, and the saved input each writer reads behind the `MemoInput` interface. | Yes |
| [output.py](output.py) | The memo output model and citation marker checks. | Yes |
| [charts.py](charts.py) | Resolves chart markers from the Financial Analysis Set. | Yes |
| [evidence_coverage.py](evidence_coverage.py) | Works out coverage notes from the saved evidence. | No |
| [runs.py](runs.py) | Run records, `MemoPublication`, and `MemoFailureType`. | Yes |

The main tests:

```text
tests/
├── services/
│   ├── test_research_memo.py
│   └── test_research_memo_runner.py
└── database/
    ├── test_research_memo_final_lifecycle.py
    └── test_research_memo_financial_persistence.py
```

Run them from the repository root (the database tests need Docker):

```bash
uv run pytest -q tests/services/test_research_memo.py tests/services/test_research_memo_runner.py tests/database/test_research_memo_final_lifecycle.py tests/database/test_research_memo_financial_persistence.py
```

## Rules to keep

- A run keeps its saved input and configuration for life. Recovery must not
  read current defaults or prompt files.
- Never edit a registered prompt file. Its hash check fails new runs.
- A failure from an older attempt never fails a newer one. Only the current
  attempt reflects the job's state.
- A saved cancellation doesn't fail the job, so a later delivery can recover.
- The writer has no tools and no web search. Citations must come only from
  saved evidence.
