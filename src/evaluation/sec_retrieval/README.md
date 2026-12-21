# SEC retrieval evaluation

This package evaluates how well SEC filing retrieval recovers labelled evidence
for a pinned `sec-core` Question Set. An evaluation fixes a question set, a
document set, a retrieval scenario, and a golden evidence set. It prepares the
selected filings, runs each labelled question's fixed queries, scores the ranked
chunks, and stores the results. The package contains no checked-in evaluation
corpus; supply the YAML inputs and ingest their source filings before
running it.

Run every command in this guide from the repository root. The
[retrieval score history](evals.md) lists benchmark changes, dated scores,
database run IDs, and the commands that reproduce them.

`run_evaluation(session, dependencies, request)` in [evaluator.py](evaluator.py)
is the application interface. It takes an `EvaluationRequest` from
[loaders.py](loaders.py) and returns a durable run ID, terminal status, scores,
and error detail. Invalid requests and inputs raise `ValueError` before the run
is claimed. Evaluation and ResearchJob retrieval both execute fixed queries and
pool unique cited chunks through the [ResearchJob retrieval module](../../app/services/research_jobs/sec_evidence/retrieval.py); evaluation searches its
pinned prepared document set, while runtime searches an authorized Pinned
Retrieval Scope (the full Selected Filing Set for historical configurations).
The `just sec-retrieval-eval` command composes the production adapters for
evaluation.

For a runtime comparison, use the same resolved retrieval configuration and
documents. Evaluation's candidate scope comes from its manifest; ResearchJob
retrieval searches its saved subset. `latest_filings` settings never select or
trim evaluation documents or golden labels, including configuration-based runs.

Changing latest counts alone leaves document, scenario, and golden input digests
unchanged; it changes the configuration execution digest for new configured runs.

## Run an evaluation

Follow the [local runtime prerequisites](../../../docs/runtime-configuration.md#local-setup-prerequisites)
for dependencies, a pgvector database, storage bucket and the local policy
catalog. Start infrastructure with `just infra-up`, apply migrations with
`PYTHONPATH=src uv run alembic upgrade head`, and make sure the pinned SEC filings
are already stored. The command reads those filings, creates or reuses chunks
and embeddings, and writes evaluation results.

Shared database session setup validates ORM mappings before database work;
schema changes still require the migrations above.

With no options, it uses the local AAPL document set
(`document_sets/aapl-2026-sec-v1.yaml`), baseline scenario
(`scenarios/aapl-2026-baseline-v2.yaml`), and golden set
(`golden_sets/aapl-v3.yaml`) with `sec-core-v3`. Paths are resolved relative to this package, so
the defaults work regardless of the current directory. IDs and versions come
from the YAML files; the loader validates their cross-file references.

```bash
just sec-retrieval-eval
```

### Override manifests and score cutoffs

To run another input combination, pass any of the manifest paths through
the same recipe:

```bash
just sec-retrieval-eval \
  --document-set path/to/document-set.yaml \
  --scenario path/to/scenario.yaml \
  --golden-set path/to/golden-set.yaml \
  --question-set path/to/question-set.yaml
```

Any omitted path keeps its local default (`sec-core-v3` for the question
set and `aapl-v3` for the golden set). Older scenarios with complete policy
settings can use these defaults: omitting `keyword_policy` or setting
`enabled: false` runs their semantic queries only; `enabled: true` also uses
v3's curated keyword wording. To reproduce a historical v2 evaluation, pass
both its v2 Question Set and matching golden set explicitly. For example, a change to
`rrf_k` only needs `--scenario path/to/new-scenario.yaml`.

`--k` accepts distinct positive cutoffs and defaults to `5` when omitted.
The evaluator retrieves each question once, then scores the same pooled ranking
using its first K chunks at every requested cutoff. Aggregate metrics average
the saved per-question results. Multiple K values produce one evaluation
database row whose `aggregate_metrics` JSON contains one entry per cutoff.

The requested cutoffs are stored when a run is created, even if execution later
fails. The command prints the run UUID and terminal status. A completed run has
per-question results and aggregate metrics; if any labelled question fails,
the run is marked failed and has no aggregate scores.

Repeating the same pinned
inputs and K values returns the existing terminal run. Changed input digests,
evaluator or matching-policy versions, or K values identify a new run.

## Evaluate champion or private retrieval settings

Pass `--configuration` to evaluate the production champion or a private YAML
configuration using the shared strict loader. Supply your own stored-document
manifest and golden labels that match the configuration's pinned Question Set:

```bash
just sec-retrieval-eval \
  --configuration src/app/services/research_jobs/sec_evidence/configurations/champion-v6.yaml \
  --document-set path/to/document-set.yaml \
  --golden-set path/to/golden-set.yaml
```

For a private configuration, replace the configuration path with your YAML file.
See the [production configuration guide](../../app/services/research_jobs/sec_evidence/configurations/README.md)
for its format. The loader resolves relative Question Set paths beside that file
and pins the full Question Set, representation policies, search settings, RRF
constant, and evidence-selection K.

Configuration mode rejects `--scenario` and `--question-set`; omit `--k`, or
supply only the configuration's exact K. Conflicting options fail before any
database work. The command reports them, like other invalid inputs, as usage
errors with exit status 2.
To experiment with another K, change `evidence_selection.k` in a private
configuration.

Manifest, golden-set, question-ID, and span-document reference mismatches fail
before document preparation. Matching policy and metrics, including the 90%
span-coverage threshold, remain owned by evaluation. Production configurations
contain no benchmark corpus or golden labels.

New configuration-based runs freeze `inputs.configuration` and
`inputs.execution_digest`. Question results retain complete method outcomes and
the fused `pooled` ranking, plus `rankings.selected` from the same cutoff operation
used by ResearchJob packets. Scores use that configured K. Execution settings,
the evaluation inputs, and evaluator/matching versions identify the run;
renaming a configuration or changing its provenance alone reuses an existing
terminal result and its original snapshot.

`provenance.source_eval_run_id` declares where the configuration originated. It
is descriptive metadata and requires no database lookup of that source run.
Evaluation creates its own run UUID and prints it with the terminal status;
the declared source ID does not become the new run's ID. Repeating identical
evaluation inputs returns their existing terminal run.

Invocations without `--configuration` retain the legacy scenario, Question Set,
and multi-K behaviour described in [Run an evaluation](#run-an-evaluation).
Their input snapshots and identity digests remain compatible; historical YAML
and stored runs are unchanged.

## Inputs and validation

| Input | Contents |
| --- | --- |
| Question set | Versioned research questions and their fixed queries. The default is `sec-core-v3`; pass `--question-set` to evaluate another version. |
| Document set | `document_set_id`, `version`, and one or more SEC document identities (`cik`, `accession_number`, `document_name`, `document_sha256`). The documents must already exist in the document repository and object storage. |
| Scenario | `scenario_id`, `version`, `document_set_id`, and complete chunking and embedding policies alongside versioned query and retrieval policies. The embedding policy pins a model revision, dimension, normalization, query prefix, and batch size; the retrieval policy includes a positive `rrf_k`. |
| Golden set | `evaluation_set_id`, `version`, Question Set ID and version, `document_set_id`, and labelled questions. Each evidence requirement has an ID, a `required`, `supporting`, or `contextual` role, and acceptable source spans. |

### Validate manifests and source spans

Inputs are strict YAML: duplicate keys, aliases, and unknown model fields are
rejected. Validated inputs get a canonical SHA-256 `content_digest`; a supplied
digest must match. The draft loader checks references between the files.
Before execution, source validation also checks each pinned filing's bytes
and each golden span's structural section path, half-open
character offsets, and selected-text SHA-256. Draft requirements may have no
spans while being annotated; an executable golden set requires spans.

### Check scenario policies against production

Scenarios must use policies that ResearchJob retrieval can run. The draft
loader calls production's `require_executable_retrieval` in
[retrieval_configuration.py](../../app/services/research_jobs/sec_evidence/retrieval_configuration.py)
with the scenario's policies and the pinned Question Set, before any database
work. It rejects these scenarios:

- A query policy other than `fixed/v1`, or a retrieval policy other than `rrf/v1`.
- An embedding policy other than `sentence_transformers`, or one without a pinned commit revision.
- A chunking tokenizer that `tiktoken` doesn't provide.
- A changed definition under a reserved chunking or embedding identity, or a retired `sec_document` parser version.
- Keyword alternatives under an enabled `postgres_fts/v1` policy.

Configuration mode applies the same rule when it loads the configuration.

### Change chunking policies

For a new chunk-size or overlap experiment, put the full chunking policy in the
scenario YAML:

```yaml
chunking_policy:
  policy_id: sec_document
  version: aapl-1000-50-v1
  strategy: document
  tokenizer: cl100k_base
  max_tokens: 1000
  overlap_tokens: 50
```

The scenario loader validates these fields, and preparation uses both policies
directly to create or reuse representations. Their full specifications are
saved with the evaluation input and included in its content digest. Give a
changed policy a new ID or version. Active v2 scenarios in `scenarios/` contain
both complete policies; the old v1 input files are preserved unchanged in
`.scratch/legacy_scenarios/` for historical run audits. Those v1 files cannot
be passed to the current evaluator because they lack full policy settings.

### Enable keyword search

To enable hybrid retrieval, add this optional policy at the scenario's top level:

```yaml
keyword_policy:
  policy_id: postgres_fts
  version: v1
  enabled: true
  text_search_config: english
```

Omitting the policy or setting `enabled: false` runs semantic search only.
Omitted policies preserve existing scenario digests. A supplied keyword policy
is included in the scenario digest, input snapshot, and run's policy identities.
The supported `postgres_fts/v1` policy uses PostgreSQL `plainto_tsquery` with the
English configuration: all non-stopword terms in the keyword wording
must match, with English stemming. `postgres_fts/v2` additionally accepts a
nonempty list of alternative wordings: all terms within an entry must match,
and entries are joined with OR. Both versions treat a string identically.
Embedding query prefixes apply only to semantic search.

### Supply keyword wording

Each fixed query can supply an optional, nonblank `keyword_query`:

```yaml
question_id: revenue
query_id: revenue-10k
query: Annual current and prior-year revenue by product and service category
keyword_query: net sales category
result_limit: 5
filters:
  form_type: 10-K
```

Keyword search uses `keyword_query` when supplied and otherwise uses `query`.
Semantic search always embeds `query`. Both methods retain that fixed query's
filters and result limit, including questions with multiple queries. Curated
wording is preserved exactly and participates in the Question Set digest.
Omitted or null wording preserves existing digests; blank text is rejected.
Give changed Question Sets a new version and update the golden set's reference.

### Use keyword alternatives

For keyword alternatives, use `postgres_fts/v2` and supply a list:

```yaml
keyword_query:
  - maturities
  - term debt
  - commercial paper
  - loans
  - principal payments
```

Alternatives produce one deduplicated keyword ranking with one shared
`result_limit`; they do not add separate contributions to RRF. Empty lists and
blank entries are rejected, and enabled v1 evaluation scenarios reject lists.
Exact entries and ordering are retained in the Question Set digest and run
snapshot.

### Preserve candidate eligibility

Keyword candidates require the same pinned documents, completed chunking
operations, exact completed embedding policy, and query filters as semantic
search. A GIN expression index on chunk content supports matching; apply the
Alembic migrations before running it. Keyword matches are ordered by descending
`ts_rank` relevance and then chunk ID. Each method returns at most the fixed
query's `result_limit` and records its own cited ranking. Both lists contribute
their ranks to the question's RRF pool; cosine and text-relevance scores are
never compared. An empty keyword list completes successfully.

## Run the curated semantic and hybrid pair

The tracked [sec-core-v3.yaml](../../app/services/research_jobs/sec_evidence/question_sets/sec-core-v3.yaml)
adds curated keyword wording to all 104 questions from `sec-core-v2`.
It retains their semantic queries, filters,
limits, IDs, and order. `golden_sets/aapl-v3.yaml` retains all v2 evidence
requirements and source spans and updates the Question Set version reference.
The paired scenarios share the baseline's chunking and embedding specifications,
query policy, and RRF settings. They differ only in `keyword_policy.enabled`
and the resulting content digest. Defaults select the v3 Question Set and
matching golden set; the scenario controls whether keyword search runs.

Run both with the same manifests and cutoffs from the repository root:

```bash
sec_eval_dir=src/evaluation/sec_retrieval
sec_question_set=src/app/services/research_jobs/sec_evidence/question_sets/sec-core-v3.yaml
for method in semantic hybrid; do
  just sec-retrieval-eval \
    --document-set "$sec_eval_dir/document_sets/aapl-2026-sec-v1.yaml" \
    --question-set "$sec_question_set" \
    --golden-set "$sec_eval_dir/golden_sets/aapl-v3.yaml" \
    --scenario "$sec_eval_dir/scenarios/aapl-2026-keyword-$method-v1.yaml" \
    --k 1 --k 3 --k 5 --k 10
done
just sec-retrieval-compare SEMANTIC_RUN_ID HYBRID_RUN_ID
```

The document, scenario and golden manifests remain local; a fresh checkout needs
its own pinned corpus and those input files. Always use the same curated
Question Set for both runs: comparing a v2 semantic run with a v3 hybrid run
changes the baseline and suppresses deltas.

## Annotate new evidence spans

The local golden set must contain reviewed spans before evaluation can run.
Golden manifests are ignored by Git and must be supplied for each checkout.
The separate `spans.py` reviewer CLI is for authoring labels in a
new or draft golden set. It needs a question, requirement, source filing, and
section offsets because those are the reviewer's selections. It prints the
selected passage for confirmation and emits a YAML fragment; it does not run
the evaluation. Start it with `--help` to list its required options:

```bash
PYTHONPATH=src uv run python -m evaluation.sec_retrieval.spans --help
```

## Compare completed runs

Compare two completed runs by their printed UUIDs:

```bash
just sec-retrieval-compare FIRST_RUN_ID SECOND_RUN_ID
```

### Check baseline compatibility

The JSON comparison reports each scenario's policies and aggregate scores.
Each score includes its exact numerator and denominator plus a `decimal` JSON
number between 0 and 1, written at full floating-point precision. This is
computed for older stored runs as well. Delta values include the exact
fractional difference and its signed `decimal` value.

`score_deltas` are second-run minus first-run values at shared K cutoffs when
document, Question Set, and golden-set digests and evaluator and matching-policy
versions agree. Different requested K sets are reported in
`differing_baseline_fields`, but shared cutoffs are still compared. Other
baseline differences or no shared cutoff leave `score_deltas` null. Scenario
policies may differ because they are the variables being compared.

### Inspect method rankings

To inspect method hits and fusion changes, read the stored question rankings
for the two run UUIDs:

```sql
SELECT run_id, question_id,
       rankings -> 'queries' AS method_rankings,
       rankings -> 'pooled' AS fused_ranking
FROM sec_retrieval_question_results
WHERE run_id IN ('SEMANTIC_RUN_ID', 'HYBRID_RUN_ID')
ORDER BY question_id, run_id;
```

Each query ranking records `query_id`, `search_method`, and cited `results` in
method rank order, including empty keyword lists. Each pooled entry records its
cited `chunk` and `rrf_score` in fused rank order. For a shared K, compare the
first K pooled chunk IDs: IDs present only in hybrid were gained, and IDs
present only in semantic were displaced. Follow those IDs back to the method
lists to see keyword hits and overlap. The run's input snapshot retains the
exact curated wording; `policy_identities.keyword` retains the search policy.

The run's `policy_identities.retrieval` also records `mode` (`semantic` or
`hybrid`) and ordered `search_methods` (`["semantic"]` or
`["semantic", "keyword"]`). A missing or disabled keyword policy means
semantic mode. These fields describe the configured methods even when a search
returns no hits; `rrf/v1` continues to identify the shared fusion algorithm.

## Scoring

The [Question Set](../../app/services/research_jobs/sec_evidence/question_sets/sec-core-v3.yaml)
defines one or more fixed search queries per question. Each query has its own
`result_limit` and filters, which apply before search. The query results are
deduplicated and fused into one ranked chunk list **per question**; different
questions do not share a ranking. K selects the first K chunks from that list,
not K results from each query. Raising K does not fetch more chunks than the
queries' `result_limit` values allow.

### Pool queries within each question

The local golden set attaches evidence requirements to questions, not to
individual queries. If a question has separate 10-K and 10-Q searches, both
searches' results compete for that question's top K positions. No positions are
reserved for a query, form, or requirement. At a small K, 10-K chunks could
fill the selected list and leave required 10-Q evidence below K, even when the
10-Q search returned it.

### Score span recovery

At each K, `span_coverage/v1` compares the selected chunks with every
requirement for that question. A chunk can cover a labelled span only when its
document SHA-256 and structural section path match; the scorer then intersects
their section-relative character offsets. It unions intersections across
selected chunks, and a span is recovered at 90% coverage. Any recovered
acceptable span recovers its requirement, regardless of which query retrieved
the chunk.

Question success and minimum complete K require every `required`
requirement; evidence requirement recall includes every role. The reported
aggregate recall averages per-question recall, so it need not equal the total
recovered-requirement count divided by the total requirement count.

This evaluation stops after scoring and storing retrieval results. It does not
generate an answer from the selected chunks or grade answer quality.

### Read diagnostics and exact scores

Results retain merged intersections, exact rational coverage, contributing
chunk and query IDs, and unrecovered reasons (`insufficient_coverage`,
`below_k`, `lost_in_fusion`, or `no_matching_chunk`). A question with no required
labels is complete at K=0. Macro metrics average question scores and count
evaluated questions, requirements, spans, and unrecovered requirements at each
K.
New runs store `decimal` alongside each exact fractional score and coverage
value. The ratio remains authoritative because repeating fractions cannot be
represented exactly by a finite JSON decimal.

## Files

| File | Responsibility |
| --- | --- |
| `contracts.py` | Immutable Pydantic models and identity, uniqueness, policy, offset, and digest validation for the three inputs. |
| `loaders.py` | `EvaluationRequest` and its defaults, strict YAML loading, request and cross-file reference checks, and production policy checks. Returns one `EvaluationInputs` for a configuration or scenario run, with its snapshot, policy identities and identity digest. |
| `spans.py` | Reading pinned source bytes, parsing them, and verifying spans; also the [span annotation CLI](#annotate-new-evidence-spans). |
| `resolver.py` | Read-only lookup of manifest documents, with their form types, and verification of stored checksums and object locations. |
| `preparation.py` | Creation or reuse of complete chunk sets and embeddings for the resolved documents under the scenario's policies. Returns the prepared candidate scope. |
| `retrieval.py` | Runs each fixed query through production's shared retrieval and fusion, limited to the prepared scope, and rejects citations outside it. |
| `scoring.py` | Span coverage scoring of one question at each K, the rule for valid K values, and macro metrics averaged from per-question results. |
| `evaluator.py` | `run_evaluation`: load inputs, verify spans, claim or reuse the run, then retrieve and score each question. |
| `runs.py` | Run and question-result persistence, run status, the saved snapshot layout, and the exact-fraction encoding. |
| `run.py` | Evaluation command and production adapter construction. Reports invalid requests as usage errors. |
| `compare.py` | Completed-run comparison CLI and score deltas for compatible baselines. Reads saved runs through `runs.py`. |
| [evals.md](evals.md) | Dated benchmark results and reproduction commands. |
