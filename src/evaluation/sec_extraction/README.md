# SEC extraction quality

This check measures the production single-question assessment path against
reviewed evidence. Retrieval selects passages in production; this check supplies
passages directly to the question agent. Expected statuses, reference proposals
and review notes stay outside the assessment agent's input. An evaluation-only
review agent then judges each saved assessment against that evidence and the
fixture rubric. Both agents make live calls.

The tracked inputs live in [benchmarks/](benchmarks/README.md). The
[extraction score history](evals.md) describes each benchmark's labels and lists
dated scores and saved run IDs.

## Run a check

You need the repository environment with configured LiteLLM, Redis and
PostgreSQL, and the `8c2e4a6b0d19` Alembic migration applied.

1. Optional. Validate fixtures, reference citations and run bounds without
   model calls:

    ```sh
    just sec-extraction-eval --validate-only --prepared-inputs /path/to/prepared-inputs.json
    ```

2. Run the assessment and its review:

    ```sh
    just sec-extraction-eval --live --prepared-inputs /path/to/prepared-inputs.json
    ```

3. Read the printed line: case and supported-finding counts, assessment and
   review failures, combined cost (with a known subtotal when unknown), and the
   report path.

Without `--fixtures`, the command uses the nine synthetic cases in
[benchmarks/fixtures.yaml](benchmarks/fixtures.yaml). Eight have evidence, and
the repository tracks no prepared span inputs for them. Without inputs, only the
evidence-free case runs:

```sh
just sec-extraction-eval --live --case empty
```

To use another benchmark, see [Choose a benchmark](#choose-a-benchmark).

### Supply prepared span inputs

Each selected case with evidence needs a verified prepared HTML span manifest,
or preflight fails before any model call. Pass a JSON or YAML mapping keyed by
case ID with `--prepared-inputs`; when you select cases with `--case`, supply
the matching subset. The runner verifies each manifest and its rendered view
against the frozen case input before dispatch. The Python evaluation API
accepts the same recovered manifests. To produce them, see
[Create your own evaluation](#create-your-own-evaluation).

### What a run does

The [run plan](plan.py) selects cases, verifies and freezes the prepared inputs,
and checks [bounds](#combined-execution-bounds). The live command then creates a
PostgreSQL run that freezes the selected source files and their hashes,
resolved settings, prices, labels, package versions and explicit unknown
metadata. See
[assessment evaluation storage](../../../docs/database-design.md#assessment-evaluation-checkpoints)
for the schema.

The default [candidate configuration](configuration.py) measures Luna/low with
`span_ids/v1`. It inherits production's question and signed-change
instructions and execution limits, apart from a 6,000-token output allowance.
New production batches use Luna/xhigh with the same policy. Nonempty evidence
calls production `run_question_agent`; empty evidence uses production's
model-free assessment and still gets review. All measurements are saved before
[the review agent](reviewer.py) reviews successful cases one by one. The
reviewer sees the question, guidance, expected status, qualifiers, gaps, the
assessment and the excerpts each finding cites. It treats source text and the
assessment as untrusted data and has no retrieval, tools or delegation.

The YAML output is a readable local copy that includes the saved `run_id`.

### Durable checkpoints

[Evaluation checkpoints](checkpoint.py) commit each measured case, review and
summary in short database sessions outside provider calls; the
[evaluation store](evaluation_store.py) reads and writes the records and the
[checkpoint contract](checkpoint_contract.py) defines the interface. A live run
always has a durable checkpoint.

Before each provider request, the run commits a request allowance and
invocation owner. It checkpoints each response, provider error and validation
feedback before the next request. An unanswered reservation stays charged at
its full allowance, and no other owner retries it. A failed checkpoint stops
later model calls and names the missing storage step. The local YAML report
never replaces a missing database checkpoint.

### Grade findings and answers separately

New runs grade with the v2 finding review, which pins the
`extraction-review/v2` schema and `extraction-review-rubric/v2` validator. Each
grader version is one contract in [review_contract.py](review_contract.py), and
`review_contract(configuration)` is the only place that maps a reviewer's pins
to it. Build a reviewer snapshot with `review_configuration(assessment)`, pin
its route, settings and limits in the envelope, and
[price it](#change-the-model-and-prices).

One v2 review grades each finding against its own Cited Passages, including each
shared excerpt once and omitting full chunks. It records factual support,
unrelated citations, and direction and change amount (correct, incorrect,
missing or inapplicable). The answer verdict records coverage and quotes
contradicted or unsupported clauses. An absent answer gets inapplicable
coverage but still gets status, qualifier and gap checks. The verdict is bound
to the measurement digest. Compare runs with the v2 finding and answer metrics;
`eligible_for_initial_route` scores v1 claims, so it is always false for v2.

The v1 claim grader is retired. Saved v1 reports and runs still load, replay
and compare, but preflight refuses a v1 reviewer for a new run or rerun.

### Calibrate the finding grader

Preflight the packaged AAPL controls without model calls:

```sh
just sec-extraction-eval --calibrate-review --validate-only
```

The controls use exact filing excerpts and prewritten outputs: a supported
Wearables finding without its signed change, an insufficient units-only
citation, swapped years, and corrected synthesis. Expected verdicts stay
outside the request. Pass the reviewer snapshot or envelope to `--configuration`
with the matching `--prices`. `--calibrate-review --live` runs only the
reviewer and records expected and observed outcomes in
`summary.review_calibration`. Its default output is
`results/review-calibration.yaml`; [resume its review](#resume-an-interrupted-review)
with `--output` set to that report.

## Choose a benchmark

Pass a benchmark with `--fixtures`. The [score history](evals.md#benchmark-labels)
explains each benchmark's labels and limits; read it before using scores as a
release gate.

| Benchmark | Cases | Use it to |
| --- | --- | --- |
| [Synthetic](benchmarks/fixtures.yaml) (default) | 9 | Cover edge cases cheaply |
| [Real filing evidence](#test-real-filing-evidence) | 6 | Check behaviour on real excerpts |
| [Expanded real benchmark](#check-the-expanded-real-benchmark) | 36 | Validate a larger real sample |
| [Span-12](#preflight-the-portable-12-case-span-benchmark) | 12 | Test numerical comparisons; needs the owner's archive |
| [Your own](#create-your-own-evaluation) | Any | Evaluate without the owner's data |

Automated tests own separate inputs under `tests/`.

### Freeze a fixture's review record

Keep a fixture's review record next to it, named `<stem>-review.json`, where
`<stem>` is the fixture file name without its extension: `fixtures-real.yaml`
pairs with `fixtures-real-review.json`. A new run freezes that file, when it
exists, as the `fixture_review` source document. Its checksum joins the
benchmark checksums that a [paired comparison](#compare-saved-runs) must match,
so copy or move the fixture and its record together.

### Test real filing evidence

[fixtures-real.yaml](benchmarks/fixtures-real.yaml) holds six frozen cases from
Apple, Alphabet and Ford filings, with a
[second review record](benchmarks/fixtures-real-review.json). Loading checks
input hashes, source scope, case agreement and reference quotations. Validate
them, then run a small Luna/low experiment on the two earlier failure questions:

```sh
just sec-extraction-eval --validate-only \
  --fixtures src/evaluation/sec_extraction/benchmarks/fixtures-real.yaml \
  --prepared-inputs /path/to/prepared-inputs.json

just sec-extraction-eval --live \
  --fixtures src/evaluation/sec_extraction/benchmarks/fixtures-real.yaml \
  --case aapl-geographic-drivers-partial --case aapl-quarterly-gross-margin \
  --max-cases 2 --max-requests 12 --max-estimated-cost-usd 0.10 \
  --prepared-inputs /path/to/prepared-inputs.json \
  --output .scratch/assessment-real.yaml
```

Each case normally needs one assessment and one review call; the request
ceiling includes retries. To run all six, omit `--case` and the three ceilings;
the defaults allow their maximum 36 requests. Selection keeps fixture order,
rejects unknown IDs and is saved in the report.

### Check the expanded real benchmark

[fixtures-real-expanded.yaml](benchmarks/fixtures-real-expanded.yaml) adds 30
reviewed cases to the six above, across 10-K, 10-Q and 8-K filings, with its
[review record](benchmarks/fixtures-real-expanded-review.json). Ford's 10-K and
8-K cases are held out of configuration tuning for final evaluation. Validate
all 36 without provider calls:

```sh
just sec-extraction-eval --validate-only \
  --fixtures src/evaluation/sec_extraction/benchmarks/fixtures-real-expanded.yaml \
  --prepared-inputs /path/to/prepared-inputs.json \
  --max-cases 36 --max-requests 216 --max-estimated-cost-usd 10
```

These bounds only allow validation. A live run needs its own request and cost
decision. Reports embed the selected inputs and labels, so replay doesn't depend
on later fixture edits.

### Preflight the portable 12-case span benchmark

The owner's Span-12 benchmark lives in the configured S3-compatible bucket at
`evals/sec-extraction/span-12/v1/benchmark.zip`; the owner copy is in the
`investment-agent` bucket on local RustFS. Ask the owner for access or a copy,
or [create your own evaluation](#create-your-own-evaluation).

Set `STORAGE_ENDPOINT`, `STORAGE_BUCKET`, `STORAGE_KEY`, `STORAGE_SECRET` and
`STORAGE_USE_SSL` for an account that can read the object. From the checkout
root, fetch the archive into the Git-ignored cache, which checks it against the
[pinned SHA-256](benchmark_bundle.py), and validate the 12 cases:

```sh
benchmarks=src/evaluation/sec_extraction/benchmarks
bundle=.scratch/eval-bundles/span-12/v1
LITELLM_MASTER_KEY=sk-test just sec-extraction-saved fetch-prompt-bundle
LITELLM_MASTER_KEY=sk-test just sec-extraction-eval --validate-only \
  --fixtures "$bundle/fixtures-span-12.yaml" \
  --configuration "$benchmarks/span-12-control.yaml" \
  --prepared-inputs "$bundle/span-12-prepared.json"
```

If the owner sends the ZIP file, check it against `BUNDLE_SHA256` and extract
its three files into `$bundle`. Publish dataset changes under a new versioned
key and pin the new digest.

The archive holds `fixtures-span-12.yaml`, its `fixtures-span-12-review.json`
record and `span-12-prepared.json` manifests. The fixture pins each manifest
digest, so a different projection needs a new benchmark digest. Validation then
needs no database or model calls. Both Span-12 envelopes pin the
`span-assessment/v1` [answer form](../../app/services/research_jobs/question_assessment/README.md#answer-forms),
so runs send the output tool description the original runs received.

Optional. With the archive in the default cache and Docker running, exercise all
12 inputs, both prompt arms and checkpoints with fake models:

```sh
uv run pytest -q tests/services/benchmark_sec_extraction_portable_span.py \
  tests/services/benchmark_sec_extraction_prompt_experiment.py
```

The manual **SEC assessment benchmark** GitHub Actions workflow runs these
checks. It needs repository variables `SEC_EVAL_STORAGE_ENDPOINT`,
`SEC_EVAL_STORAGE_BUCKET` and optional `SEC_EVAL_STORAGE_USE_SSL` (default
`true`), and secrets `SEC_EVAL_STORAGE_KEY` and `SEC_EVAL_STORAGE_SECRET`.

### Compare the signed-change prompt

The [control envelope](benchmarks/span-12-control.yaml) and
[signed-change envelope](benchmarks/span-12-signed-change.yaml) share the 12
cases, spans, key, limits and rubric. Both assess with Luna/low and grade with
v2 Luna/high. The candidate asks for both periods and values, a signed
direction and the size of the change. [Experiment validation](prompt_experiment.py)

Preflight both envelopes locally. The report prints the instruction diff, case
order, and request and cost ceilings:

```sh
LITELLM_MASTER_KEY=sk-test just sec-extraction-saved prompt-preflight
```

| Stage | Plan |
| --- | --- |
| Assessment | 24 invocations, up to 72 requests, USD 0.3744 initial allowance |
| Review | 24 invocations, up to 72 requests, USD 0.0864 initial allowance |
| Both run envelopes, including recovery | At most 144 requests and USD 1 |
| Calibration (separate review-only run) | Four controls, at most 12 requests, USD 0.0144 |

Calibrate with the pinned reviewer, then run each arm and record its run ID.
Use fresh output paths for every new run:

```sh
benchmarks=src/evaluation/sec_extraction/benchmarks
bundle=.scratch/eval-bundles/span-12/v1
just sec-extraction-eval --calibrate-review --live \
  --configuration "$benchmarks/span-12-control.yaml" \
  --max-cases 4 --max-requests 12 --max-estimated-cost-usd 0.0144 \
  --output .scratch/span-12-calibration.yaml

just sec-extraction-eval --live \
  --fixtures "$bundle/fixtures-span-12.yaml" \
  --prepared-inputs "$bundle/span-12-prepared.json" \
  --configuration "$benchmarks/span-12-control.yaml" \
  --output .scratch/span-12-control-run.yaml

just sec-extraction-eval --live \
  --fixtures "$bundle/fixtures-span-12.yaml" \
  --prepared-inputs "$bundle/span-12-prepared.json" \
  --configuration "$benchmarks/span-12-signed-change.yaml" \
  --output .scratch/span-12-signed-change-run.yaml
```

[Resume](#resume-an-interrupted-review) any arm whose review stopped early, then
compare the runs with the control first and rescore numeric coverage locally:

```sh
just sec-extraction-eval --live --resume --output .scratch/span-12-signed-change-run.yaml
just sec-extraction-saved compare CONTROL_RUN_ID CANDIDATE_RUN_ID --prompt-only --format json
just sec-extraction-saved numeric-coverage .scratch/span-12-signed-change-run.yaml
```

The prompt-only comparison checks the archived envelopes, requests, manifest
pins, reviewers and pricing before scoring saved verdicts with
[prompt_scores.py](prompt_scores.py). [How to read the scores](evals.md#how-to-read-the-scores)
explains the per-case grades; the [chronological results](evals.md#chronological-results)
list each arm's scores.

### Create your own evaluation

You don't need the owner's bucket. Copy the
[synthetic fixture](benchmarks/fixtures.yaml), give it your own `fixture_id`
and `review_identity`, and replace its cases with your questions, ordered
evidence, expected statuses and reference proposals. Check quoted excerpts
against your evidence, and include only figures it supports in numeric keys.
See the [fixture schema](fixtures.py).

```sh
mkdir -p .scratch/my-sec-eval
cp src/evaluation/sec_extraction/benchmarks/fixtures.yaml \
  .scratch/my-sec-eval/fixtures.yaml
LITELLM_MASTER_KEY=sk-test just sec-extraction-eval --validate-only \
  --fixtures .scratch/my-sec-eval/fixtures.yaml \
  --prepared-inputs .scratch/my-sec-eval/prepared-inputs.json
just sec-extraction-eval --live \
  --fixtures .scratch/my-sec-eval/fixtures.yaml \
  --prepared-inputs .scratch/my-sec-eval/prepared-inputs.json \
  --output .scratch/my-sec-eval/run.yaml
```

Reference proposals cite by exact quotation, but the assessment uses
`span_ids/v1`, so each case with evidence needs a
[prepared span input](#supply-prepared-span-inputs). For an existing run, take
the mapping from `run.snapshot.source_documents.prepared_inputs.text` in its
[export](#inspect-saved-database-runs). For new filings, prepare each case from
checksum-verified HTML and serialise it with `saved_span_input`; see
[span preparation](../../app/services/research_jobs/question_assessment/README.md#span-id-citations).
The [smoke envelope](benchmarks/smoke-span-ids.yaml) pins the retired v1
grader, so it loads but cannot run. Keep your fixtures in local scratch or
storage you control, and name any review record by the
[naming rule](#freeze-a-fixtures-review-record).

## Inputs and report

Defaults resolve from this package's directory; explicit relative paths resolve
from your working directory.

| Default | Purpose | Override |
| --- | --- | --- |
| [benchmarks/fixtures.yaml](benchmarks/fixtures.yaml) | Reviewed cases, expectations and attribution | `--fixtures` |
| [benchmarks/prices.yaml](benchmarks/prices.yaml) | GPT-6 Luna token prices, model identity and source | `--prices` |
| Evaluation candidate configuration | Assessment settings; the reviewer inherits its route and settings | `--configuration`: a saved assessment snapshot or a versioned envelope |
| `results/evaluation.yaml` | Measurements, review diagnostics and quality/cost summary | `--output` |

### Override experiment inputs

```sh
just sec-extraction-eval --live --fixtures /path/to/fixtures.yaml \
  --prices /path/to/prices.yaml --configuration /path/to/configuration.yaml \
  --output /path/to/experiment.yaml
```

A versioned envelope freezes `envelope_id`, `version`, `benchmark_id`, the
SHA-256 `benchmark_digest` of the fixture set, ordered `case_ids`, complete
`assessment` and `reviewer` snapshots, and the three run ceilings. The loader
verifies its content digest when present. Preflight rejects a different fixture
set, unknown cases, an uninstalled citation policy, an unsupported reviewer
contract, a `--case` or ceiling override, and any rendered question over the
pinned byte limit. The Python entry point enforces the same pins. Flat saved
assessment files still work and use the selected fixtures and CLI ceilings.
Prices stay a separate input, checked against both model identities.

### Change the model and prices

Change the configuration and price source together:

1. Set `model_alias` and, when present, `resolved_model_identity` to the prices
   file's `model`.
2. Supply verified provider rates, `source`, and `checked_on` date.
3. Select a supported `provider_route` and compatible `model_settings`.
4. Remove the old `content_digest`, validate the new snapshot, and save it.
5. Register the matching gateway route before running evaluation.

Missing or mismatched prices reject a new live run before any request.
Historical reports without a price model stay readable.

### Report contents and lifecycle

The [report records](records.py) wrap an `ExtractionRun` in `run`, with a
progress `state`, `review_configuration`, `budget`, `review_executions`,
`review_reservations`, `review` and `summary`. The run keeps detached inputs
and expectations, the exact configuration and digest, prices, assessments,
citations, model messages, attempts, failures, usage, cost estimates, timings,
package versions and reported model names. Envelope runs keep the envelope.

| State | Meaning |
| --- | --- |
| `awaiting_review` | Assessment measurements have been saved. |
| `reviewing` | Automated review is in progress. |
| `complete` | Review has finished. Quality and selection checks remain separate. |
| `review_incomplete` | Review could not finish. |

Each valid `CaseReview` is bound to its case ID and output digest. Validation
rejects missing, duplicate or incorrect rubric keys and non-boolean verdicts. A
v2 verdict covers each finding ID once and names only that finding's excerpts;
saved v1 verdicts list claims instead.

### Review outcomes and selection

The [summary](summary.py) separates finding support, qualifier preservation and
missed gaps from deterministic status and citation checks; `ExtractionSummary`
documents each field. Assessment failures skip review and fail their
qualifier/gap rubric. A reviewer failure saves the failed attempt, stops review
and marks it incomplete. Selection requires complete valid review, passing
quality scores, known costs and reported model identities for both stages.
Saved manual reviews stay readable but cannot qualify.

### Save reports and keep experiments

Reports are written to a temporary sibling and atomically replace the
destination; a failed write keeps the previous report. The default command
replaces `results/evaluation.yaml`, so use `--output` to keep experiment
history. Results are ignored by Git.

## Saved runs

Most operations take a database run ID and read the run through the
[frozen run reader](frozen_run.py) and the [saved-run commands](cli.py). Review
resume and numeric rescoring read a local report instead.

| Operation | Command | Reads | Model calls |
| --- | --- | --- | --- |
| [Inspect or export](#inspect-saved-database-runs) | `just sec-extraction-saved inspect RUN_ID` | Database run | None |
| [Check](#check-a-saved-run) | `just sec-extraction-saved check RUN_ID` | Database run | None |
| [Compare](#compare-saved-runs) | `just sec-extraction-saved compare FIRST_RUN_ID SECOND_RUN_ID` | Two database runs | None |
| [Replay](#replay-saved-responses) | `just sec-extraction-saved replay RUN_ID` | Database run | None |
| [Rerun](#rerun-saved-settings-as-a-new-experiment) | `just sec-extraction-saved rerun RUN_ID --live --output PATH` | Database run | New assessment and review |
| [Resume review](#resume-an-interrupted-review) | `just sec-extraction-eval --live --resume --output PATH` | Local report, checked against the database | Unfinished reviews only |
| [Score numeric coverage](#score-numeric-coverage-on-saved-responses) | `just sec-extraction-saved numeric-coverage PATH` | Local report or case file | None |

`open_frozen_run` validates the saved `RunSnapshot`, checks every case, attempt
and review against it, and reports what the requested operation still lacks. A
`FrozenRunError` lists corrupt records separately from missing prerequisites.

### What "resume" means here

- **Review resume** (`--live --resume`) finishes the review stage of a run whose
  assessments are all saved. It reads the local report named by `--output` and
  never repeats or continues an assessment.
- **Resume readiness** (`check RUN_ID --require resume`) only reports whether
  the database side of review resume would accept the run.
- To measure cases again, including an unfinished assessment stage, start a
  [rerun](#rerun-saved-settings-as-a-new-experiment), which creates a new
  linked run.

### Inspect saved database runs

Read the frozen method, settings, inputs, case outputs, issues, attempt usage,
reviews and summary of a committed run. Each command reads the latest committed
checkpoint in a fresh session:

```sh
just sec-extraction-saved inspect RUN_ID --format json
just sec-extraction-saved export RUN_ID --output .scratch/assessment-run.yaml
just sec-extraction-saved export RUN_ID --output .scratch/assessment-run.json --format json
```

Both preserve the run without filling missing fields. An export is a database
snapshot, not a new evaluation report.

### Check a saved run

```sh
just sec-extraction-saved check RUN_ID --require replay
```

The [integrity check](integrity.py) verifies saved identities, digests,
settings, source checksums, attempt identities and review links, and prints
JSON. A corrupt record always fails the command. `--require replay` or
`--require resume` also fails when that operation's prerequisites are missing;
neither runs the operation.

- Replay readiness: the installed citation policy reads the saved schema
  version, and response and attempt evidence is complete.
- Resume readiness: [`committed_review_executions`](recovery.py) accepts the
  database records, so no review invocation is unfinished, no reservation is
  unanswered, and each review matches its output and rubric. It also needs a
  runnable v2 reviewer, the installed schema version, saved execution limits
  and source snapshots. Review resume also checks the local report.

### Compare saved runs

```sh
just sec-extraction-saved compare FIRST_RUN_ID SECOND_RUN_ID --format json
```

The [comparison](comparison.py) checks both runs' frozen benchmark, benchmark
source checksums, selected cases and method, and the paired report rejects
incompatible runs. `--non-paired` shows separate summaries with no paired
denominator or pooled score. `--prompt-only` scores the
[signed-change experiment](#compare-the-signed-change-prompt). Configuration,
price, budget and package differences are reported alongside.

Every selected case stays in the denominator, including unfinished cases,
failures and abstentions. Citation mechanics, status checks and saved verdicts
have separate metrics. Numeric summaries show the known sum and the known and
unknown case counts. Cost keeps a known subtotal but stays unknown when any
request lacks usage; unanswered reservations and missing traces stay explicit
unknown work. Issuer and form groups overlap, so don't add their totals. Timing
covers admission wait, provider latency and stage elapsed time; prompt sizes are
compared with the original evidence. The comparison doesn't review anything
again.

### Replay saved responses

Recompute citation outcomes without provider calls:

```sh
just sec-extraction-saved replay RUN_ID
```

The command prints a new `citation-replay/v1` run ID linked to the original. It
keeps per-response schema and citation outcomes, canonical original ranges and
source-run provenance, and references the original review IDs. Replay requires
the saved configuration, component and dependency versions, benchmark and
source hashes, rendered request, manifest pin and complete responses; missing
pins, unknown provider work and truncated capture fail. It recovers saved
manifests without current segmentation and never modifies the checkout.

### Rerun saved settings as a new experiment

```sh
just sec-extraction-saved rerun RUN_ID --live --output .scratch/rerun.yaml
```

The new run links to its parent and reuses its inputs, prepared manifests,
prompts, rubric, model settings, prices and limits; current YAML defaults are
never loaded. It performs new paid assessment and review, so outputs can
differ. The [rerun preflight](rerun.py) checks saved source and request hashes,
case order, component and reviewer versions, budgets, gateway aliases and
upstream account access before creating the run. Every saved package must be
installed at its saved version; the error names the package. The preflight
retrieves each upstream model through OpenAI with the configured key without
generating tokens, so that key must belong to the gateway's account. Moving
aliases don't pin provider weights, and the command doesn't change source code
or Git state.

### Resume an interrupted review

```sh
just sec-extraction-eval --live --resume --output /path/to/report.yaml
```

Without `--output`, it reads `results/evaluation.yaml`. Review resume validates
the saved assessment stage, measurement digests and review identities, reuses
completed reviews and calls only unfinished ones. A complete report prints its
summary without requests, and a complete v1 report stays readable, but an
incomplete v1 report cannot finish. Saved evidence, rubric, configurations,
prices and ceilings apply; `--case`, `--validate-only` and `--prepared-inputs`
are rejected. Reports without saved budgets or a complete assessment stage
cannot resume. One process must own the output file.

#### Resume accounting

Prior accounted work plus the worst-case unfinished reviews must fit the
original ceilings. Failed attempts count. Missing token usage reserves the
attempt's saved allowance while its cost stays unknown.
`budget_accounted_requests` and `budget_accounted_cost_usd` show these charges
separately from known usage.

#### Interrupted review reservations

Each dispatch saves a `review_reservations` entry in the local report, then
commits the review request and a database reservation before each provider
request. Saving the review's diagnostics replaces the entry;
`unrecorded_review_invocations` counts those left. Review resume reconciles
them with the database [review checkpoint](recovery.py):

- A committed review missing locally is adopted without a call.
- A local entry without a database reservation is dropped, and the case is
  reviewed again if the budget allows.
- An unfinished invocation or unanswered reservation stops resume, because the
  provider may have done unrecorded paid work.

Nothing closes an unfinished invocation. `check RUN_ID --require resume`
reports the same refusal; keep the run as evidence and
[rerun](#rerun-saved-settings-as-a-new-experiment) it.

### Score numeric coverage on saved responses

Score a saved YAML or JSON report or a single case measurement locally. The
[Wearables example](../../../tests/fixtures/sec_extraction/wearables-coverage.yaml)
keeps a historical finding with evaluation-local identities:

```sh
just sec-extraction-saved numeric-coverage tests/fixtures/sec_extraction/wearables-coverage.yaml
```

It reports two of two source amounts and zero of one derived delta, with
separate counts and matched expectation IDs for the answer and findings, the
scorer version, key digest and output digest. Source material, rationale and
citation IDs aren't scored.

A case's `numeric_answer_key` (`numeric-answer-key/v1`) labels each
`source_amounts` entry with metric, period, unit, decimal value and expected
fields (`answer`, `findings` or both). A `derived_deltas` entry names earlier
and later amount IDs; the scorer subtracts earlier from later. Use a
percentage-point unit for differences between percentages, and omit deltas the
source can't support. Unlabelled cases report `not_applicable`.

The `numeric-coverage/v2` scorer recognises signed decimals, comma grouping,
currency symbols, and negative percentages such as `(4)%` and `(4%)`. Phrases
such as `fell by $109 million` and `$109 million lower` give a delta its
negative sign. Declare abbreviations, rounding or other scales with
`equivalent_forms`, such as `35.577 billion`. Each expectation counts once per
field. Review, not the scorer, checks bounds, complex negation, periods, units,
direction and support.

## Combined execution bounds

Defaults cap a run at 12 cases, 54 requests across both agents and $0.50
estimated token cost; override them with `--max-cases`, `--max-requests` and
`--max-estimated-cost-usd`. The [run plan](plan.py) checks inputs, citation
form, model settings, prices and bounds once, for validation, live runs, reruns
and prompt preflight alike, and rejects before any provider call. It counts a
review and every retry for each case, and never shortens the fixture set. The
nine default cases reserve at most 51 requests and $0.1332.

| Per-invocation allowance | Assessment default | Review default |
| --- | --- | --- |
| Provider attempts, including retries | 3 | 3 |
| Cumulative input tokens | 96,000 | 16,000 |
| Cumulative output tokens, including reasoning | 6,000 | 4,000 |
| Input/output bytes per request | 1,048,576 / 65,536 | 262,144 / 32,768 |
| Provider/output correction retries | 1 / 1 | 1 / 1 |
| Timeout, including shared admission | 600 seconds | 90 seconds |

Both stages call production's `run_bounded_call`, so review gets the same byte,
capacity and Redis admission checks, model route and failure classification as
the question agent, with SDK and gateway retries disabled. Review has its own
output schema and rubric validator. Token limits are cumulative per invocation,
so preflight doesn't multiply them by retries.

## Models and price provenance

The evaluation uses `gpt-6-luna` via `litellm/openai` (Responses) with low
reasoning effort, reasoning IDs disabled and the `default` service tier; review
inherits the route and settings from [configuration.py](configuration.py). The
[model page](https://developers.openai.com/api/docs/models/gpt-6-luna) and
[pricing page](https://developers.openai.com/api/docs/pricing), checked on
16 November 2026, list $0.10 input and $0.50 output per million tokens for
standard short-context requests. The 96,000 input-token limit stays below the
272,000-token long-context threshold. Another tier, regional endpoint or larger
context needs its own prices.

### Verify the gateway route

[LiteLLM's model guide](https://docs.litellm.ai/blog/gpt_6_sol_luna) maps
`gpt-6-luna` to `openai/gpt-6-luna`, and the
[gateway configuration](../../../litellm_config.yaml) adds it with retries
disabled. After updating a local gateway, run `docker compose restart litellm`.
`GET /v1/models` confirms registration; upstream `GET /v1/models/gpt-6-luna`
confirms account access without generating tokens. If either fails, fix it
before a live run; don't substitute another model.

### Interpret token cost estimates

[Token prices](pricing.py) own every cost rule. The pre-run estimate prices both
agents' allowances at uncached rates. Actual estimates use every recorded
attempt, including retries and failed attempts. A zero token count means the
provider didn't report usage, which keeps that stage and the total unknown,
never free. Estimates exclude gateway markup, taxes and cache discounts; they
are not provider bills.

## Production boundary

Production settings and existing jobs' saved configurations are unchanged.
Production never reads evaluation inputs, labels or results.

## Verify without live calls

Tests use fake models, disallow real model requests and run the actual
admission scripts on fake Redis:

```sh
uv run pytest -q tests/services/test_sec_extraction_quality.py \
  tests/services/test_sec_extraction_review.py
```
