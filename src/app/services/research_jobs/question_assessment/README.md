# Question assessment

This stage answers each research question in a job from the SEC filing
passages selected for that question. A model drafts each answer and cites
passages by ID, and application code checks every citation against the filing
text before saving. It exists so the memo makes only claims that trace back to
exact filing text, checked by code rather than trusted to the model.

## Where it fits

```text
sec_evidence -> question_assessment -> research_memo
```

- Takes: the job's published SEC Evidence Packet, with up to K selected
  passages per question (8 in the champion).
- Produces: a Complete Assessment Set, with one saved assessment and its Cited
  Passages for every question.
- Called by: `prepare_sec_research` in [pipeline.py](../pipeline.py).
- Entry point:
  `assessment_set.prepare_question_assessment_set(*, packet, context, session_factory)`.
  Calling it again for the same job is safe: completed questions are reused,
  and only unfinished ones run.
- The [ResearchJob guide](../README.md#a-jobs-life) shows the whole pipeline.

## How it works

1. [assessment_set.py](assessment_set.py) creates the job's assessment batch,
   or recovers a saved one. A batch is one assessment run for a job. A new
   batch pins the model, instructions, and limits.
2. It runs up to 10 questions at once. A worker claims each question before
   running it. A question with no selected passages is saved as
   `insufficient_evidence` without a model call.
3. [span_preparation.py](span_preparation.py) gets the saved citation spans for
   each passage. [span_manifest.py](span_manifest.py) numbers each sentence or
   table row, and renders the passages with those IDs.
4. [visible_request.py](visible_request.py) builds the model-visible request:
   the prompt with the rendered passages, the instructions, and the answer
   form's schema. [agent.py](agent.py) rejects a request over the input byte
   limit, and [model_call.py](model_call.py) calls the model within the
   question's limits and a rate limit shared by all workers through Redis. The agent has no
   tools. It sees only the question, its answer guidance, its passages, and
   the batch's [answer form](#answer-forms).
5. [citations.py](citations.py) resolves each cited span ID to its exact filing
   text. If the model cites an ID that doesn't exist, it's told which IDs don't
   exist and asked again, up to its output retry limit.
6. When every question has a result, the stage publishes the Complete
   Assessment Set.

### Span ID citations

The model cites by span ID, never by copying text or offsets. Each selected
passage is labelled `E1`, `E2`, and so on, and its spans are numbered
`E1-S1`, `E1-S2`. The model returns findings that point at local passage
references, and each passage lists its span IDs. Code turns each passage into
a Cited Passage with its own ID and exact text.

### Answer forms

The answer form is the JSON schema the model fills in to return its
assessment. Each form version is registered in `ANSWER_FORMS` in
[citations.py](citations.py), with its schema committed in
[answer_forms/](answer_forms/) and the parser that checks replies. A new batch
saves the current version, `SPAN_SCHEMA_VERSION`, and its schema.

Before any model call, and whenever saved results are read, `answer_form`
looks up the batch's version. It refuses a version that isn't registered, or a
saved schema that differs from the committed file. The agent then sends the
saved schema unchanged, so an unfinished batch of any registered version can
resume. Pydantic AI checks each reply against the `Proposed*` models, then the
form's parser checks it. A rejection from either is sent back to the model as
schema feedback, within the output retry limit.

Both registered versions, `span-assessment/v1` and `span-assessment/v2`, have
the same structure and parser. v1 also carries the class docstrings of the
nested `Proposed*` models as descriptions, and sends the output tool
description its original runs received. v2 uses Pydantic AI's default tool
description.

### Assessment statuses

| Status | Required result |
| --- | --- |
| `answered` | An answer and cited findings, with no missing information and no unresolved conflict. |
| `partial` | An answer and cited findings, with named missing information and no unresolved conflict. |
| `insufficient_evidence` | No answer. No unresolved conflict. |
| `conflicting_evidence` | At least one unresolved conflict, each citing two or more passages. |

All four count as complete. The checks confirm structure and citations. They
don't judge whether a passage supports a claim.

## What it saves

| Table | Repository | Holds |
| --- | --- | --- |
| `gold_question_assessment_batches` | [`QuestionAssessmentRepository`](../../../../database/crud/question_assessment/question_assessments.py) | One batch per job, with its pinned configuration and budget |
| `gold_question_executions`, `gold_question_execution_attempts` | `QuestionAssessmentRepository` | Each question's execution, and every attempt with its claim and failure |
| `gold_question_assessments`, `gold_question_cited_passages` | `QuestionAssessmentRepository` | Each saved assessment, its findings, and its Cited Passages |
| `gold_question_assessment_sets` | [`QuestionAssessmentSetRepository`](../../../../database/crud/question_assessment/question_assessment_sets.py) | The published Complete Assessment Set |

The [database guide](../../../../../docs/database-design.md#question-assessments)
covers batches, claims, attempt history, and evidence retention.

## When it fails

A failed question fails the job with cause `preparation_failed`. The stage
raises `QuestionAssessmentBatchExecutionError`, which carries the question ID,
`.failure_type`, and `.reason`.

The question's attempt row holds the record:
`gold_question_execution_attempts.failure_type`, with details in
`failure_snapshot`. `QuestionExecutionFailureType` in
[execution_records.py](execution_records.py) lists the types, such as
`timeout`, `malformed_output`, and `budget_exhausted`.

## Common changes

| Change | Where |
| --- | --- |
| Model | `sec_question` in `AGENT_REGISTRY`, [`src/app/agents/settings.py`](../../../agents/settings.py), which also sets output tokens and output retries. Model names resolve through `litellm_config.yaml`; see [investment agents](../../../../../docs/investment-agents.md). New jobs only. |
| Prompt | `QUESTION_AGENT_INSTRUCTIONS` and `SIGNED_CHANGE_INSTRUCTIONS` in [configuration.py](configuration.py). New jobs only. |
| Limits and concurrency | `initial_configuration` in [assessment_set.py](assessment_set.py). New jobs only. |
| Answer form | Commit the new schema in [answer_forms/](answer_forms/), register it in `ANSWER_FORMS` with its parser, and raise `SPAN_SCHEMA_VERSION` in [citations.py](citations.py). Keep earlier versions registered so their batches still run and read. If the `Proposed*` structure in [contracts.py](contracts.py) changes, give earlier versions their own parser. New jobs only. |
| Shared rate limit | Set per environment; see [provider capacity](../../../../../docs/runtime-configuration.md#shared-question-assessment-provider-capacity). |
| Add a question | Questions come from the SEC Evidence Question Set; see [sec_evidence](../sec_evidence/README.md#common-changes). |

<a id="batch-limits"></a>Each question has request, token, size, retry, and time
limits. The batch also has request and token limits across all its questions,
saved in the database so they hold across workers.

After changing the model or prompt, run `just sec-extraction-eval` and read
the answers; see the [extraction guide](../../../../evaluation/sec_extraction/README.md).

## Files

| Module | What it does | Public |
| --- | --- | --- |
| [assessment_set.py](assessment_set.py) | Entry point. Creates or recovers the batch, runs questions, and publishes the set. | Yes |
| [citations.py](citations.py) | Registers the answer forms, resolves span IDs, and checks a cited result before saving and after reading. | Yes |
| [answer_forms/](answer_forms/) | The committed JSON schema of each registered answer form. | No |
| [contracts.py](contracts.py) | Statuses, citation rules, result models, and `CompleteAssessmentSet`. | Yes |
| [inputs.py](inputs.py) | Question inputs and the job context. | Yes |
| [agent.py](agent.py), [model_call.py](model_call.py) | Check the request's size, and run one model call within its limits. The extraction grader uses the same `run_bounded_call`. | No |
| [visible_request.py](visible_request.py) | Build the model-visible request, and verify a saved one for evaluation. | No |
| [provider_capacity.py](provider_capacity.py) | The rate limit shared by all workers through Redis. | No |
| [store.py](store.py), [execution_records.py](execution_records.py) | Database adapters with short sessions; saved attempts, execution outcomes and failure types. | No |
| [span_preparation.py](span_preparation.py), [span_manifest.py](span_manifest.py) | Get each passage's saved spans, number them, and render the evidence the model sees. | No |
| [configuration.py](configuration.py) | The pinned configuration, its limits, and the default instructions. | No |

The main tests:

```text
tests/
├── services/
│   ├── test_sec_question_runner.py
│   ├── test_sec_question_assessment_set_executor.py
│   └── test_sec_citation_resolution.py
└── database/
    ├── test_question_assessments.py
    └── test_question_claims.py
```

Run them from the repository root (the database tests need Docker):

```bash
uv run pytest -q tests/services/test_sec_question_runner.py tests/services/test_sec_question_assessment_set_executor.py tests/services/test_sec_citation_resolution.py tests/database/test_question_assessments.py tests/database/test_question_claims.py
```

## Rules to keep

- A batch keeps its pinned configuration. Recovery must give the same inputs.
- Nothing shortens evidence to fit a limit. Too-large input fails as
  `input_rejected`, so answers never rest on cut text.
- A cited result is checked before saving and again when read. Stored data
  can't bypass the checks.
- The model receives exactly the answer form saved with its batch. A batch
  runs and reads only when its form version is registered and its saved
  schema equals the committed file.
- Never edit a committed answer form. Register a new version instead.
- Evaluation saves each case's model-visible request and checks it with
  `verify_saved_request` before replay, rerun, or comparison. Changing how
  the request is built stops earlier saved runs from replaying.
- Class docstrings in [contracts.py](contracts.py) never reach the model, so
  you can edit them freely. Put guidance for the model in the versioned
  instructions.
- Removing a version from `ANSWER_FORMS` retires it: its saved batches can no
  longer run or be read.
- Passing a batch limit still saves a valid assessment, then raises. Paid-for
  work isn't thrown away.
