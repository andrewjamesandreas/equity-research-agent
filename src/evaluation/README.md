# Evaluation

This package measures production paths beside the application: SEC parsing,
retrieval, extraction and chunking time, and the memo writer. Each workflow's
guide owns its inputs, commands and rules; this page shows where to find them.

## Workflows

| Workflow | Measures | Command | Needs | Writes to |
| --- | --- | --- | --- | --- |
| [Parser](sec_parser/README.md) | Recognised Items, passage placement and chunk offsets on pinned filings, against the change's merge-base | `just sec-parser-checkpoint "<change>"` | Postgres and the local filing caches; `--fetch` downloads missing filings. The pre-push hook also runs a comparison. | Postgres |
| [Retrieval](sec_retrieval/README.md) | Recovery of labelled evidence with ResearchJob's fixed queries and fusion | `just sec-retrieval-eval` | Postgres with pgvector, the storage bucket and the stored source filings | Postgres |
| [Extraction](sec_extraction/README.md) | The single-question assessment, graded by an evaluation-only reviewer | `just sec-extraction-eval --live` | Postgres, Redis and LiteLLM; live model calls | `sec_extraction/results/evaluation.yaml` and Postgres |
| [Memo writer](research_memo/README.md) | The memo writer on a saved ResearchJob input | `just memo-writer-eval`; add `--live` for a trial | Postgres and private object storage; live model calls with `--live` | The `--output` report, Postgres and object storage |
| [Chunking time](chunk_time_benchmarking/README.md) | Parser and chunker wall-clock time on the Google 2025 10-K | `just chunk-time-benchmark` | The checksum-pinned filing under `.scratch/` | `.scratch/chunk-time-benchmarking/` |

## Score history

Dated results live beside each workflow: [parser results](sec_parser/evals.md),
[retrieval scores](sec_retrieval/evals.md), [extraction scores](sec_extraction/evals.md)
and [chunking timings](chunk_time_benchmarking/evals.md). The memo evaluation
has no score history yet.

## Shared conventions

- Run commands from the repository root. The `just` recipes set
  `PYTHONPATH=src`; set it yourself when you run a module directly.
- Local inputs and outputs go under `.scratch/`. Git ignores it, and the
  extraction reports under `sec_extraction/results/`.
- Production never imports this package. An import-linter contract stops `app`
  and `database` importing `evaluation`, and the backend image excludes it.
- Table models live in `src/database/`. Each evaluation reads and writes its own
  rows: `evaluation_store.py` for extraction and memo, `runs.py` for parser
  and retrieval.
- [Shared evaluation code](common/README.md) writes reports atomically, labels
  runs with their commit and package versions, and bounds database waits. It
  holds no evaluation's rules.
