# ResearchJob services

This package turns a submitted ticker into a saved Research Memo. A
ResearchJob passes through four stages: two gather evidence, one answers
research questions from SEC filings, and one writes the memo. The
[Taskiq worker](../../task_queue/worker.py) runs the pipeline in
[pipeline.py](pipeline.py). The API calls [submissions.py](submissions.py) to
submit a job or resume its memo, and [reports.py](reports.py) for read-only
views of jobs, outcomes, and saved memos. The
[end-to-end user flow](../../../../docs/user-flow.md#5-follow-the-analysis-lifecycle)
shows what the owner sees at each step.

## A job's life

A job's `status` moves through these values. The
[lifecycle repository](../../../database/crud/research_jobs/lifecycle.py) is
the only code that changes it.

```text
pending -> running -> completed
   |          |-----> insufficient_evidence
   |          \-----> failed
   \----------------> failed   (queueing or startup failed)
```

The worker calls `run_full_pipeline` for a new job:

```text
run_full_pipeline
├── start_research_job: pending -> running
├── financial_evidence, which runs alongside
│   sec_evidence -> question_assessment
├── no usable evidence -> insufficient_evidence
└── research_memo: delivery.deliver -> completed or failed
```

If either evidence branch fails, the pipeline cancels the other, waits for
both, and fails the job. A job with neither a
Financial Analysis Set nor a Cited Passage ends as `insufficient_evidence`
without a memo.

Once memo writing starts, only the memo stage can end the job. If it fails
before claiming the memo, the job stays `running` and the job page offers
**Resume memo**, which queues `resume_saved_memo`.

## The stages

| Stage | Takes → produces | Entry point |
| --- | --- | --- |
| [financial_evidence](financial_evidence/README.md) | The job's ticker → Financial Analysis Set, or a saved reason none is available | [`preparation.prepare_financial_evidence`](financial_evidence/preparation.py) |
| [sec_evidence](sec_evidence/README.md) | The job's ticker and pinned retrieval settings → SEC Evidence Packet: up to K passages per question, 8 in the champion | [`packets.prepare_evidence_packet`](sec_evidence/packets.py) |
| [question_assessment](question_assessment/README.md) | SEC Evidence Packet → Complete Assessment Set | [`assessment_set.prepare_question_assessment_set`](question_assessment/assessment_set.py) |
| [research_memo](research_memo/README.md) | Complete Assessment Set, plus any Financial Analysis Set → saved Research Memo | [`delivery.deliver`, `delivery.resume`](research_memo/delivery.py) |

sec_evidence also runs at submission: it checks the owner's retrieval
settings and pins them to the new job.

## Follow one question through a job

This example follows one question from
[`sec-core-v3.yaml`](sec_evidence/question_sets/sec-core-v3.yaml) for a job on
AAPL. IDs, text, and counts are illustrative.

1. sec_evidence searches the job's filings for `q01-products-services-10k`,
   "What are the company's principal products and services?", and selects up
   to 8 passages.
2. question_assessment labels the passages `E1` to `E8`, splits each into
   numbered spans, and sends them to the model. The model cites spans by ID only (abridged):

   ```json
   {"status": "answered",
    "answer": "iPhone, Mac, iPad, wearables, and services.",
    "findings": [{"finding_ref": "F1", "statement": "...", "passage_refs": ["P1"]}],
    "passages": [{"passage_ref": "P1", "evidence_ref": "E3", "span_ids": ["E3-S2"]}]}
   ```

   The stage checks that `E3-S2` exists, then saves its exact text as a Cited
   Passage with its own ID.
3. research_memo gives the model every Cited Passage under a short label,
   such as `Q1.E3-S2`. The model cites the label:

   ```text
   Apple sells iPhone, Mac, iPad and wearables [[passage:Q1.E3-S2]].
   ```

4. The stage replaces each label with its Cited Passage ID, as in
   `[[passage:6f1c2a9e-0b7d-4c1e-9a53-2d8e4f7b1c30]]`, and rejects an unknown
   label. It then saves the memo in `gold_research_memo_runs` and marks the
   job `completed` in the same transaction.

## Words used in every stage

All four stage guides use these terms. The
[glossary](../../../../GLOSSARY.md) defines domain terms such as Cited Passage.

- Pinned: saved when work starts and reused on every retry. A pinned setting
  is stored as a snapshot, so later configuration changes affect new jobs only.
- Champion: the default SEC retrieval configuration,
  [`champion-v6.yaml`](sec_evidence/configurations/champion-v6.yaml).
  Submission pins it to a job unless the owner supplies their own.
- Publish: save a stage's finished output, once and unchanged, for the next
  stage to read.
- Claim: an expiring token a worker saves before calling a model. Another
  worker can take over only when the claim expires or the attempt fails.
  Only question_assessment and research_memo use claims.
- Recover: reuse saved work when the queue delivers a job again or a claim
  expires. Resume is the owner's **Resume memo** action after an interruption.
- Complete Assessment Set: one saved assessment for every question, published
  when the last one finishes.

## When a job fails

Start with `research_job.failure_cause` and `failure_detail`; locally, run
`docker compose exec db psql -U postgres investment_db` to read them. The
[cause table](../../../../docs/database-design.md#failure-cause-and-detail)
says which step sets each cause. The detail is internal text, never shown to
the owner.

Then search the worker log, in the `just dev-up` terminal, for the job ID.
A preparation failure logs
`ResearchJob <id> preparation failed` with its traceback. A memo failure logs
`ResearchJob <id> memo run <run id> failed`.

Each stage saves its own reason:

| Stage | Table and column | Values listed in |
| --- | --- | --- |
| sec_evidence | `sec_filing_processing_jobs.failure_detail` and `unsearchable_cause` | [`UnsearchableFilingCause`](../../../database/documents/models.py) |
| question_assessment | `gold_question_execution_attempts.failure_type` | [`QuestionExecutionFailureType`](question_assessment/execution_records.py) |
| financial_evidence | `financial_unavailability.reason`; the job continues without it | [`FinancialUnavailableReason`](../../domain/financial_acquisitions.py) |
| research_memo | `gold_research_memo_runs.failure_snapshot.failure_type` | [`MemoFailureType`](research_memo/runs.py) |
| research_memo, interrupted | `gold_research_memo_interruptions.reason` | [`InterruptionReason`](../../../database/crud/research_memo/memo_interruptions.py) |

## Shared rules

- Settings are fixed per job, so a configuration change can't alter a job
  that is already running.
- No database session stays open during a model or provider call. These calls
  can take minutes and would hold connections and locks.
- Only the worker holding a live claim saves a result. A slow worker can't
  overwrite newer work.
- A claim lasts the pinned timeout plus 30 seconds. The extra time lets the
  worker save after a call that ends at the timeout.
- The caller commits. Lifecycle methods only add a status change to the
  caller's transaction. The pipeline commits each one in its own short
  transaction, and the memo stage commits `completed` with the memo, so
  neither saves without the other.
- Code outside a stage imports only that stage's public modules, marked in each
  stage guide's Files table. `database` and `evaluation` are exempt. The
  contracts in [`pyproject.toml`](../../../../pyproject.toml) enforce this; run
  `just imports-check`.

## Run and check

Run the pipeline tests from the repository root; they need Docker:

```bash
uv run pytest -q tests/services/test_financial_memo_pipeline.py
```

To run the full suite, use `just test`. The
[test guide](../../../../tests/README.md) explains test selection and fixtures.

To run a job locally, start the system with `just dev-up`, then submit a
ticker with the [CLI](../../cli/README.md#submit-an-analysis) or the
[API](../../../../docs/user-flow.md#3-submit-an-analysis).

To measure a change's effect on results, run the stage's evaluation:
`just sec-retrieval-eval` for sec_evidence, `just sec-extraction-eval` for
question_assessment, or `just memo-writer-eval` for research_memo.
financial_evidence has no evaluation.
