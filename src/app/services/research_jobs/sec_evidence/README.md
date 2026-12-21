# SEC evidence

This stage finds the SEC filing passages for each question a job asks and
publishes them as the job's SEC Evidence Packet. Question assessment answers
only from these passages, so this stage decides what filing evidence the memo
can use. Searching once and saving the result means later stages and resumed
memos read the same evidence without searching again. The stage calls no
language model; its only model is the embedding model that turns filing text
and queries into vectors.

## Where it fits

```text
sec_evidence -> question_assessment -> research_memo
```

- Takes: the job's pinned retrieval configuration, which holds its Question
  Set, and the company's SEC filings.
- Produces: a `PublishedEvidencePacket` with up to K passages per question.
- Called by: `prepare_sec_research` in [pipeline.py](../pipeline.py).
- Entry point: `packets.prepare_evidence_packet(research_job_id, user_id)`.
  Calling it again is safe: a repeated or concurrent call returns the matching
  published packet.
- <a id="admit-new-input"></a>At submission, [admission.py](admission.py)
  checks trial and custom research input, and the job saves its configuration;
  see the [API guide](../../../../../docs/api.md#trial-workload-admission).
- The [ResearchJob guide](../README.md#a-jobs-life) shows where the stage runs.

## How it works

1. [packets.py](packets.py) runs the job's SEC Filing Processing Job if it is
   still pending. That job downloads, chunks, and embeds the filings; the
   [documents guide](../../documents/README.md) explains it.
2. [retrieval_scope.py](retrieval_scope.py) picks the latest filings of each
   form, and the stage saves that choice once.
3. [retrieval.py](retrieval.py) runs each question's fixed queries, the
   searches written into the SEC Evidence Question Set (Question Set for
   short), inside the scope. Semantic search always runs; keyword search runs
   when the configuration enables it.
4. Reciprocal rank fusion (RRF) merges each question's rankings into one, and
   the stage keeps the top K passages (8 in the champion).
5. The packet is saved only when every search succeeds. A search that finds
   nothing still counts as a success.

### Pinned Retrieval Scope

The scope is the set of filings a job may search. The champion,
[champion-v6.yaml](configurations/champion-v6.yaml), sets `latest_filings` to
one 10-K, one 10-Q, and one 8-K.

- A filing is eligible when SEC accepted it at or before the job's creation
  time, both in UTC.
- Within each form, the newest filing comes first.
- A missing form adds nothing. An empty scope fails the job.

### Retrieval configurations

A configuration holds the Question Set and every search setting. The champion
is the default configuration, at `CHAMPION_CONFIGURATION_PATH` in
[retrieval_configuration.py](retrieval_configuration.py). The loader saves the
validated content with the job, so recovery never reads a file.
`require_executable_retrieval` in the same module decides which policy
combinations the fixed-query search can run. The retrieval evaluation applies
the same rule to its scenarios.

## What it saves

| Table | Repository | Holds |
| --- | --- | --- |
| `sec_retrieval_configurations` | [`SecRetrievalConfigurationRepository`](../../../../database/crud/documents/sec_retrieval_configurations.py) | The configuration snapshot each job pins |
| `sec_retrieval_scopes` | [`SecRetrievalScopeRepository`](../../../../database/crud/documents/sec_retrieval_scopes.py) | The job's Pinned Retrieval Scope |
| `sec_evidence_packets`, `sec_evidence_packet_queries`, `sec_evidence_packet_citations` | [`SecEvidencePacketRepository`](../../../../database/crud/documents/sec_evidence_packets.py) | The packet, each search, and its ranked results |

The [packet rules](../../../../../docs/database-design.md#sec-retrieval-and-packets)
cover keys and recovery.

## When it fails

Any failure here fails the job. The
[lifecycle repository](../../../../database/crud/research_jobs/lifecycle.py)
reads the job's `sec_filing_processing_jobs` row and sets
`research_job.failure_cause`:

- `sec_unavailable`: `unsearchable_cause` is `sec_unavailable`, the only
  [`UnsearchableFilingCause`](../../../../database/documents/models.py).
- `sec_filing_unsearchable`: `unsearchable_accession` names a filing that
  couldn't be prepared for search.
- `sec_preparation_failed`: the processing job failed, with the reason in
  `failure_detail`, or selected no filings.
- `preparation_failed`: anything else, such as a missing scope or a broken
  configuration. The worker log holds the traceback.

## Common changes

| Change | Where |
| --- | --- |
| Embedding model | `embedding_policy` in a new configuration. See [local embedding models](../../documents/README.md#local-embedding-models). New jobs only. |
| Limits: filings per form, results per query, RRF `rrf_k`, K | `latest_filings.per_form`, each query's `result_limit`, `retrieval_policy.rrf_k`, and `evidence_selection.k` in a new configuration. New jobs only. |
| Trial limits | The `trial_max_*` settings in [settings.py](../../../config/settings.py), which `TrialWorkloadLimits` in [admission.py](admission.py) reads. New submissions only. |

To add a question, for new jobs only:

1. Copy the Question Set to a new file, such as `sec-core-v4.yaml`. Set
   `version` inside it, then add the question and its queries.
2. Copy the champion to a new file, such as `champion-v7.yaml`. Set `version`
   inside it, point `question_set.path` at the new Question Set, and remove
   `execution_digest`, a hash the loader computes and checks.
3. Evaluate it with `just sec-retrieval-eval --configuration <path>
   --document-set <path> --golden-set <path>`. The golden set must label the
   new question; the
   [retrieval evaluation guide](../../../../evaluation/sec_retrieval/README.md#evaluate-champion-or-private-retrieval-settings)
   explains the inputs.
4. Point `CHAMPION_CONFIGURATION_PATH` at the new configuration.

The champion is also the trial baseline, so a new champion changes what trial
accounts can edit.

## Files

| Module | What it does | Public |
| --- | --- | --- |
| [packets.py](packets.py) | Entry point. Prepares filings, saves the scope, and publishes the packet. | Yes |
| [retrieval.py](retrieval.py) | Searches the scope, fuses rankings, and defines `PublishedEvidencePacket`. | Yes |
| [retrieval_scope.py](retrieval_scope.py) | Picks the latest filings of each form. | No |
| [questions.py](questions.py) | Loads a versioned Question Set. | Yes |
| [retrieval_configuration.py](retrieval_configuration.py) | Loads the champion or a private configuration, and rejects policies the search cannot run. | Yes |
| [admission.py](admission.py) | Checks trial and custom research input at submission. | Yes |
| [configurations/](configurations/README.md) | The champion YAML. | No |
| [question_sets/](question_sets/) | The versioned Question Sets. | No |

The main tests:

```text
tests/
├── services/
│   ├── test_research_job_sec_evidence.py
│   ├── test_sec_filing_retrieval.py
│   ├── test_sec_retrieval_configuration.py
│   └── test_trial_workload_policy.py
└── database/
    └── test_sec_evidence_packets.py
```

Run them from the repository root (the database tests need Docker):

```bash
uv run pytest -q tests/services/test_research_job_sec_evidence.py tests/services/test_sec_filing_retrieval.py tests/services/test_sec_retrieval_configuration.py tests/services/test_trial_workload_policy.py tests/database/test_sec_evidence_packets.py
```

## Rules to keep

- Never edit a registered configuration or Question Set; add a new version.
  Saving changed content under an existing version raises an error, so new
  submissions would fail.
- Question assessment reads passages from the packet and never searches.
  Every stage then sees the same evidence.
- Searches come from a Question Set, not from the model. Custom research is
  the one exception: it builds one broad query from the owner's text.
- `questions`, `retrieval_configuration`, `retrieval_scope`, and `retrieval`
  never import `database`. Repositories import them, so the reverse would
  make a cycle. See
  [package dependency direction](../../../../../docs/database-design.md#package-dependency-direction).
