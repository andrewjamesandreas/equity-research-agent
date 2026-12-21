# Agent runtime

The agents assess SEC evidence and write the financial Research Memo.

## Runtime path

```text
Pinned SEC configuration -> bounded question execution -> Complete Assessment Set
Financial preparation -> Financial Analysis Set or provider gap
Saved outcomes with evidence -> bounded memo writer -> saved memo and completed ResearchJob
```

The application uses a LiteLLM proxy. The SEC question and memo-writer defaults
use separate `OpenAIResponsesModel` instances and the shared `LiteLLMProvider`.
The provider reads its base URL and master key from application settings. The
proxy maps configured model names to upstream providers and receives upstream
API keys through its container environment.

## Configuration and capabilities

`AGENT_REGISTRY` configures each active role's model, token budget, temperature,
output retries, thinking level and web-search level. The owning services snapshot
those settings for new runs and recover saved settings for existing runs.
Shared provider, model-route and capability types also support evaluation and
historical configuration recovery.

| Role | Structured output | Python tools |
| --- | --- | --- |
| SEC question | Question Assessment proposal | None; receives fixed owned evidence |
| Memo writer for a new span-based run | Research Memo | None. The first request includes the selected evidence. |

## Tools and output validation

### SEC question assessment

The [question assessment stage](../src/app/services/research_jobs/question_assessment/README.md#how-it-works)
uses each batch's pinned prompt, instructions, provider settings, and structured
schema. Each question keeps its own verified ResearchJob context, evidence,
messages, dependencies, usage, and execution audit. It has no search or retrieval
tools; an empty selection completes without a model call.
New batches use Luna/xhigh and pin the signed-change instructions, selectable
span IDs and span proposal schema. Each question gets up to 10 minutes,
including provider capacity waits and retries. Saved batches retain their original policy.

1. Recover a published evidence packet and execute unfinished questions through
   the bounded set executor.
2. Accept a proposal only after the application's
   [citation checks](../src/app/services/research_jobs/question_assessment/README.md)
   assign IDs and verify exact excerpts and source provenance. Evidence coverage
   remains the model's judgement; exact quotations do not establish semantic support.
3. Publish the Complete Assessment Set. Memo writing uses the saved
   assessments and any Financial Analysis Set from the concurrent FMP attempt.

### Memo writer

The `memo_writer` role uses GPT-6.2 Sol with low reasoning for a new financial
memo based on span assessments. Its single request includes exact excerpts
for cited SEC findings and copyable citations for selected financial evidence. The
writer submits its structured memo through `final_result` in the same request.
It can place a financial chart beside a paragraph by returning metric names and
saved evidence references. The application resolves the plotted values from the
selected Financial Analysis Set. The writer has no evidence lookup tools, web
search or delegation.
[Writer configuration and limits](../src/app/services/research_jobs/research_memo/README.md#limits).

Each new inline financial memo saves its selected prompt version and exact
wording. The default asks for a factual introduction and two or three
evidence-backed conclusions about the company's economics. Relative Valuation
uses peer comparisons and coverage gaps that help explain those conclusions.
[Select a financial memo prompt version](../src/app/services/research_jobs/research_memo/README.md#prompt-versions).

The application resolves the SEC labels to stored passage IDs and validates
references in the prose, assumptions and research backlog. An invalid output
ends the attempt. Missing evidence belongs in the memo’s limitations or
backlog. Reference validation checks whether the cited record belongs to this
run. Semantic support is assessed separately.

Existing memo runs recover the original prompt, model and limits from their
saved configuration.

The [durable runner](../src/app/services/research_jobs/research_memo/README.md#how-it-works)
commits claims before calls and saves outcomes separately. Validated publication
and ResearchJob completion share a transaction. Exhausted writer failure fails
the job under its current claim; terminal and superseded deliveries stop.
The [memo repository](../src/app/services/research_jobs/research_memo/README.md#what-it-saves)
retains the selected run and validates saved output against owned evidence.

## Evaluate question quality

The separate [extraction-quality check](../src/evaluation/sec_extraction/README.md)
measures the production assessment and citation-validation path. It retains
reviewed outputs and separates semantic quality, cost, latency, and retries.
Reviewed labels never enter production; there is no default second judge per question.

Production defaults come from `AGENT_REGISTRY["sec_question"]`. The question
package combines them with instructions and execution policy for new batches.
Existing batches retain their snapshots. Automated tests use fixtures under
`tests/fixtures/sec_extraction`; live evaluation owns separate
[tracked inputs](../src/evaluation/sec_extraction/benchmarks/fixtures.yaml).
Optional [real filing cases](../src/evaluation/sec_extraction/README.md#test-real-filing-evidence)
reuse Apple retrieval evidence and add Alphabet and Ford controls. Use
`--validate-only` to check fixtures without calls and `--case` to select a small run.

### Run and resume evaluation

Run the evaluation-only GPT-6 Luna assessment and review configurations:

```sh
just sec-extraction-eval --live --prepared-inputs /path/to/prepared-inputs.json
```

Both agents make live calls. Defaults resolve from the evaluator package and
save one ignored `results/evaluation.yaml` report. The standalone evaluation
defaults to Luna/low with the production `span_ids/v1` citation policy. Each
selected case with evidence needs a prepared span input; without one, the run
fails before any model call.
The command saves measurements before sequential review, then records quality
and both stages' costs. Combined request and cost bounds reject oversized runs;
failed review preserves measurements and prevents selection.

Resume interrupted or failed review without repeating assessments or completed reviews:

```sh
just sec-extraction-eval --live --resume
```

Use `--output` to select an experiment. Recovery uses that report's saved inputs
and settings and keeps previous attempts within its original ceilings. Review
uses the v2 finding grader; resume refuses to finish a report pinned to the
retired v1 grader. See
[inputs, overrides, and the report](../src/evaluation/sec_extraction/README.md#inputs-and-report).

### Dependency compatibility

Keep the compatible `genai-prices<0.1` constraint while using Pydantic AI 1.x.
Newer pricing-library usage fields otherwise cause this version to silently lose
reported token counts.

## Where to change what

| Change | Owner |
| --- | --- |
| Model, tokens, temperature, thinking, or web search | [agent settings](../src/app/agents/settings.py) |
| Retry-free model construction, request metering, and provider closing | [model requests](../src/app/agents/model_requests.py) |
| LiteLLM model mapping and proxy behaviour | [LiteLLM configuration](../litellm_config.yaml) and [Compose service](../docker-compose.yml) |
| Financial writer prompts and instructions | [Select a financial memo prompt version](../src/app/services/research_jobs/research_memo/README.md#prompt-versions) |
| Memo-writer snapshots and limits | [memo configuration](../src/app/services/research_jobs/research_memo/README.md#limits) |
| Memo-writer request, permitted tools and output validator | [memo request](../src/app/services/research_jobs/research_memo/request.py) and [memo writer](../src/app/services/research_jobs/research_memo/writer.py) |

Keep new tools dependent on a narrow typed dependency object. If a capability
needs data access, extend the relevant access interface rather than passing a
repository or database session into an agent.
