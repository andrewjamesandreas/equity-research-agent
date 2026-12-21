# SEC retrieval score history

The AAPL retrieval sweep varied chunk size, overlap, embedding model, query prefix, keyword search, and the number of chunks kept per question (K). PostgreSQL retains 39 runs from 27–30 September 2026. Of these, 37 completed and two failed before scoring. Each measured cutoff has a row below. Multiple cutoffs from one run share a timestamp and ID.

The [scorer](scoring.py) checks the first K chunks against labelled filing passages. A requirement passes when the chunks together cover at least 90% of one acceptable span in the same document and section. Macro recall averages the recovered fraction per question. A complete question recovered every required item. Scoring is deterministic. MiniLM (`all-MiniLM-L6-v2`) and BGE (`BAAI/bge-base-en-v1.5`) embed the text for retrieval. Neither acts as a judge. [Scoring definitions](README.md#score-span-recovery)

## September 2026

### Original benchmark · 19 questions

The original question and golden sets (`v1`) contain 109 requirements on 19 broad questions. At K=5, increasing overlap from 50 to 200 tokens on 1,000-token chunks lowered macro recall from 34.50% to 19.72%. On the 1,000/50 configuration, keeping 15 chunks raised recall to 55.16%.

| Database start (UTC) | Change tested | Chunk / overlap (tokens) | Retrieval | K | Macro recall | Complete questions | Requirements recovered | Database run ID |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| 27 September 2026 21:31:19 | Baseline, embedding lookup failed | 800/100 | MiniLM | 1, 5, 10, 20 | Unscored | — | — | `4f929ad1-9974-48b3-920d-a482eafed794` |
| 27 September 2026 22:15:30 | Baseline, undefined name during execution | 800/100 | MiniLM | 1, 5, 10 | Unscored | — | — | `3d00b26a-900f-4b9b-9699-6bc192b02479` |
| 27 September 2026 22:20:53 | Baseline across four cutoffs | 800/100 | MiniLM | 1 | 10.76% | 0/19 | 9/109 | `e621898e-0cdb-4b04-a0c6-8cf8ce3aae06` |
| 27 September 2026 22:20:53 | Baseline across four cutoffs | 800/100 | MiniLM | 5 | 29.84% | 1/19 | 28/109 | `e621898e-0cdb-4b04-a0c6-8cf8ce3aae06` |
| 27 September 2026 22:20:53 | Baseline across four cutoffs | 800/100 | MiniLM | 10 | 37.66% | 1/19 | 37/109 | `e621898e-0cdb-4b04-a0c6-8cf8ce3aae06` |
| 27 September 2026 22:20:53 | Baseline across four cutoffs | 800/100 | MiniLM | 21 | 39.73% | 1/19 | 43/109 | `e621898e-0cdb-4b04-a0c6-8cf8ce3aae06` |
| 28 September 2026 00:28:57 | Baseline at K=10 | 800/100 | MiniLM | 10 | 37.66% | 1/19 | 37/109 | `9d25cc94-f00c-4ef8-ba20-55ef5a4e3a3c` |
| 28 September 2026 11:02:41 | Baseline at K=5 | 800/100 | MiniLM | 5 | 29.84% | 1/19 | 28/109 | `feccb189-9258-4839-8805-1b5090a45fbf` |
| 28 September 2026 16:14:21 | Reduce chunk limit to 200 | 200/100 | MiniLM | 1 | 1.05% | 0/19 | 1/109 | `59b0861d-722d-4963-979f-8d2299251055` |
| 28 September 2026 16:14:21 | Reduce chunk limit to 200 | 200/100 | MiniLM | 5 | 5.93% | 0/19 | 5/109 | `59b0861d-722d-4963-979f-8d2299251055` |
| 28 September 2026 16:14:21 | Reduce chunk limit to 200 | 200/100 | MiniLM | 10 | 8.20% | 0/19 | 8/109 | `59b0861d-722d-4963-979f-8d2299251055` |
| 28 September 2026 16:19:04 | Repeat at K=5 only | 200/100 | MiniLM | 5 | 5.93% | 0/19 | 5/109 | `2c2fe86b-3f4a-4185-9abc-3673dd686f74` |
| 28 September 2026 16:35:37 | Raise chunk limit to 1,200 | 1200/100 | MiniLM | 5 | 22.15% | 1/19 | 22/109 | `be391d60-58c0-47be-a886-e0b4a9e0ccd1` |
| 28 September 2026 16:38:33 | Test 100-token chunks | 100/50 | MiniLM | 5 | 2.63% | 0/19 | 2/109 | `b64e036b-c3f2-4d62-95e6-ef6f1711ac23` |
| 28 September 2026 16:41:41 | Test 600-token chunks | 600/100 | MiniLM | 5 | 17.08% | 0/19 | 16/109 | `65335512-8109-41d9-be43-3dbda052216d` |
| 28 September 2026 16:43:47 | Test 1,000-token chunks | 1000/100 | MiniLM | 5 | 31.99% | 1/19 | 29/109 | `6b255f1d-e699-4e01-8047-1930dae40870` |
| 28 September 2026 16:47:36 | Raise overlap to 200 | 1000/200 | MiniLM | 5 | 19.72% | 0/19 | 21/109 | `90593017-1d53-4f92-8a53-155c0c2a1d5b` |
| 28 September 2026 16:52:30 | Remove overlap | 1000/0 | MiniLM | 5 | 23.24% | 1/19 | 22/109 | `8cb20672-cc8c-45c2-846b-92ee29f40d31` |
| 28 September 2026 16:53:34 | Test 10-token overlap | 1000/10 | MiniLM | 5 | 26.99% | 2/19 | 24/109 | `114b13fa-e256-4ef8-aa02-05074a87a683` |
| 28 September 2026 16:56:24 | Test 50-token overlap | 1000/50 | MiniLM | 5 | 34.50% | 1/19 | 36/109 | `d8462754-ba97-428c-a5e3-46e0fc7b0a73` |
| 28 September 2026 17:00:30 | Reduce chunk limit to 800 | 800/50 | MiniLM | 5 | 25.25% | 0/19 | 23/109 | `2b61c3c2-ce45-4899-83a3-5c08d555c939` |
| 28 September 2026 17:02:40 | Keep 1,000/50 and test K=8 and K=10 | 1000/50 | MiniLM | 8 | 43.01% | 3/19 | 42/109 | `702c0629-2dd5-467e-bbe8-b42e9f5f1697` |
| 28 September 2026 17:02:40 | Keep 1,000/50 and test K=8 and K=10 | 1000/50 | MiniLM | 10 | 46.63% | 4/19 | 46/109 | `702c0629-2dd5-467e-bbe8-b42e9f5f1697` |
| 28 September 2026 17:08:33 | Keep 1,000/50 and test K=15 | 1000/50 | MiniLM | 15 | 55.16% | 4/19 | 55/109 | `964d2b89-353a-48cc-9fec-f25dbb4acf31` |

A separate answerability review of the 28 September 2026 11:02:41 run rated two questions good, ten OK, and seven bad. Its record omits the reviewer’s model identity.

### Revised benchmark · 104 questions

The `v2` benchmark split the research questions into 104 narrower questions with 134 requirements and 135 acceptable spans. Compare runs within this benchmark when attributing changes to retrieval. The later `v3` and `v4` revisions kept the question bodies and labelled evidence and changed the keyword queries.

With BGE at K=5 and a 50-token overlap, raising the chunk limit from 300 to 400 to 500 gave 67.79%, 71.15%, and 65.71% recall. At 400 tokens, overlaps of 25, 50, and 100 gave 73.88%, 71.15%, and 65.87%. Adding keyword search at 400/25 raised recall to 84.46%. Increasing K from 5 to 8 then recovered nine more requirements and completed five more questions on the same rankings.

| Database start (UTC) | Change tested | Chunk / overlap (tokens) | Retrieval | K | Macro recall | Complete questions | Requirements recovered | Database run ID |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| 29 September 2026 08:26:53 | Switch to 104 atomic questions | 1000/100 | MiniLM | 5 | 52.88% | 54/104 | 73/134 | `a3dbd16f-3415-40b2-83f4-1f20aca9cf35` |
| 29 September 2026 11:28:22 | Start 20-token overlap sweep | 250/20 | MiniLM | 5 | 62.34% | 59/104 | 78/134 | `63a971ee-d7ad-4c9e-a556-224b0306344e` |
| 29 September 2026 11:41:47 | Reduce chunk limit to 100 | 100/20 | MiniLM | 5 | 38.30% | 34/104 | 49/134 | `5fd5858b-acc1-41c0-a18f-e056bd97ec32` |
| 29 September 2026 11:43:08 | Raise chunk limit to 150 | 150/20 | MiniLM | 5 | 47.76% | 42/104 | 62/134 | `46e3435b-462b-4bed-99a9-81c6816b56d0` |
| 29 September 2026 11:43:57 | Raise chunk limit to 200 | 200/20 | MiniLM | 5 | 58.01% | 54/104 | 73/134 | `6c223bbe-37b8-4422-b4b2-a3f279f85210` |
| 29 September 2026 11:44:40 | Raise chunk limit to 300 | 300/20 | MiniLM | 5 | 62.18% | 58/104 | 79/134 | `de26e4c0-0cd6-4942-949c-16003572cd19` |
| 29 September 2026 11:54:01 | Keep 250-token chunks and test overlap 10 | 250/10 | MiniLM | 5 | 62.50% | 58/104 | 76/134 | `8a196bdc-40e6-4db9-814a-538f337f60a4` |
| 29 September 2026 11:54:47 | Keep 250-token chunks and test overlap 50 | 250/50 | MiniLM | 5 | 65.87% | 64/104 | 83/134 | `39cd52f3-3c98-4afe-a133-8d6d39dc5927` |
| 29 September 2026 16:28:47 | Switch MiniLM to BGE at 250/50 | 250/50 | BGE | 5 | 63.30% | 58/104 | 79/134 | `546efe2c-aa54-4ff0-8e4c-dba802f53f21` |
| 29 September 2026 17:50:13 | Remove BGE’s query prefix at 250/50 | 250/50 | BGE, no prefix | 5 | 61.86% | 57/104 | 78/134 | `c998d695-b9cc-44db-9844-3185501a6cb6` |
| 29 September 2026 18:07:30 | Restore BGE prefix and test 200/20 | 200/20 | BGE | 5 | 60.90% | 57/104 | 76/134 | `97edea9b-48bf-4654-bab4-7c2fb1dc09e5` |
| 29 September 2026 18:09:57 | Test BGE at 300/50 | 300/50 | BGE | 5 | 67.79% | 64/104 | 83/134 | `3e7cdb8b-981b-42e7-b8fa-bf2811797bf6` |
| 29 September 2026 18:12:27 | Raise chunk limit to 400 | 400/50 | BGE | 5 | 71.15% | 69/104 | 90/134 | `d468f3a8-0395-4ea8-aeef-fcd818efa4b8` |
| 29 September 2026 18:14:52 | Raise chunk limit to 500 | 500/50 | BGE | 5 | 65.71% | 65/104 | 81/134 | `201d9222-76b4-48ae-92fb-dca1a0e6f145` |
| 29 September 2026 18:23:35 | Keep BGE and test 400/25 | 400/25 | BGE | 5 | 73.88% | 71/104 | 98/134 | `a4835e22-bced-496f-b1aa-3a13d71b39b0` |
| 29 September 2026 18:26:18 | Keep 400-token chunks and raise overlap to 100 | 400/100 | BGE | 5 | 65.87% | 64/104 | 85/134 | `3c934016-d77e-4025-8617-5bbdbc1f92d0` |
| 29 September 2026 23:48:17 | Recheck 800/100 MiniLM with v2 scenario | 800/100 | MiniLM | 5 | 65.87% | 68/104 | 88/134 | `8586c2a3-1262-45f4-9fd3-dbd54ead7eaa` |
| 29 September 2026 23:49:13 | Recheck 400/25 BGE with v2 scenario | 400/25 | BGE | 5 | 73.88% | 71/104 | 98/134 | `d48c9d6a-2df6-4441-96a2-a0eac9d79919` |
| 30 September 2026 13:48:52 | Add curated v3 keyword search to semantic search | 400/25 | BGE + keyword | 5 | 84.46% | 83/104 | 109/134 | `a122f9c8-8ddf-431f-b22c-6fa26de251cc` |
| 30 September 2026 15:13:35 | Increase K from 5 to 8 on the same fused rankings | 400/25 | BGE + keyword | 8 | 90.06% | 88/104 | 118/134 | `39869c06-d8cd-4e00-86ff-acc1defaf22d` |
| 30 September 2026 16:42:25 | Change v3 to v4 keywords and add debt alternatives | 400/25 | BGE + keyword | 8 | 90.06% | 88/104 | 118/134 | `4d5aaa33-1562-47d5-83e8-ab16b4a658c0` |

On 30 September 2026, offline rescoring of the K=5 rankings at an 80% span threshold gave 77.56% recall for semantic search and 87.34% for hybrid search. With the original 90% threshold, v3 K=7 completed the same 88 questions as K=8 but recovered one fewer requirement. K=9 and K=10 added none.

The v4 keyword experiment raised coverage of the commercial-paper span from 0% to 100%. Coverage of the principal-payment schedule fell from 100% to 0%, and quarterly geographic-driver coverage fell from 11.51% to 0%. The same 16 questions remained incomplete. Eleven involved table headings, periods, units, or adjacent rows, and five concerned geographic explanations, liquidity, or debt. Mean first-recovery reciprocal rank fell from 0.6953 to 0.6892. The selected configuration remained v3 at K=8. [Configuration and reproduction command](#best-observed-configuration-at-90-coverage)

## Best observed configuration at 90% coverage

As of 30 September 2026, the recommended configuration from the tested AAPL
runs is **400-token chunks, 25-token overlap, hybrid retrieval, the v3 curated
keywords, and K=8**. This is the best observed configuration for this pinned
benchmark; its scores measure labelled evidence recovery.

| Setting | Value |
| --- | --- |
| Chunking | `sec_document/v22`, document strategy, `cl100k_base`, 400 tokens / 25-token overlap |
| Embeddings | `sentence_transformers/v2`, pinned `BAAI/bge-base-en-v1.5`, 768 dimensions, normalized |
| Search methods | `hybrid`: `semantic` and `keyword`, five results per method per fixed query |
| Keyword search | `postgres_fts/v1`, English, curated `sec-core-v3` wording |
| Fusion | `rrf/v1`, `rrf_k: 60` |
| Selection and matching | First 8 fused chunks; `span_coverage/v1`, 90% character coverage |

The completed run is `39869c06-d8cd-4e00-86ff-acc1defaf22d`, using
the local 400/25 hybrid scenario `scenarios/aapl-2026-400-25-bge-hybrid-v1.yaml`
and v3 golden set `golden_sets/aapl-v3.yaml`. These manifests are git-ignored.

The [September results](#september-2026) cover the chunk-size and overlap
sweep, embedding models, and keyword changes. Increasing K from 5 to 8 kept three
additional chunks per question where available and raised macro recall from
84.46% to 90.06% on the same hybrid rankings.

Reproduce the recommended configuration from the repository root:

```bash
just sec-retrieval-eval \
  --document-set src/evaluation/sec_retrieval/document_sets/aapl-2026-sec-v1.yaml \
  --question-set src/app/services/research_jobs/sec_evidence/question_sets/sec-core-v3.yaml \
  --golden-set src/evaluation/sec_retrieval/golden_sets/aapl-v3.yaml \
  --scenario src/evaluation/sec_retrieval/scenarios/aapl-2026-400-25-bge-hybrid-v1.yaml \
  --k 8
```

These manifests are local and git-ignored. The configuration requires explicit
arguments; the CLI defaults remain the baseline scenario and K=5.

## Reproduce the historical v4 experiment

The local v4 experiment changes only keyword wording for annual and quarterly
PPE spending, geographic revenue drivers, and annual debt maturities. It uses
`sec-core-v4.yaml`, `golden_sets/aapl-v4.yaml` with unchanged evidence spans,
and `scenarios/aapl-2026-400-25-bge-hybrid-v2.yaml` with keyword policy v2.
Run it at 90% span recovery and K=8:

```bash
just sec-retrieval-eval \
  --question-set src/app/services/research_jobs/sec_evidence/question_sets/sec-core-v4.yaml \
  --golden-set src/evaluation/sec_retrieval/golden_sets/aapl-v4.yaml \
  --scenario src/evaluation/sec_retrieval/scenarios/aapl-2026-400-25-bge-hybrid-v2.yaml \
  --k 8
```

The changed question/golden digests cause strict run comparison to withhold
deltas against v3. Compare the saved question IDs and scores only after
verifying unchanged semantic query content and evidence labels.

## Where the sweep is stored

- The 26 original v1 scenario YAML files are under `sec_retrieval/.scratch/legacy_scenarios/` in this evaluation package. All 26 scenario names occur in the saved database runs. Later manifests live in `sec_retrieval/scenarios/`. Both directories are local and Git-ignored. Some manifests specify only a policy version. The local `src/app/services/documents/regulatory_filings/chunking_policies.yaml` resolves it to the actual token limit and overlap.
- PostgreSQL stores the dated input snapshots, policy identities, and per-cutoff scores in `sec_retrieval_evaluation_runs`. The per-question rankings and outcomes are in `sec_retrieval_question_results`. Use `just sec-retrieval-compare FIRST_RUN_ID SECOND_RUN_ID` for compatible snapshots. [Comparison rules](README.md#compare-completed-runs)
- The local `sec_retrieval/.scratch/aapl-result-k5.json` export contains the original K=5 baseline. The root `.scratch/sec-retrieval-analysis-2026-09-30/` directory holds the later semantic, hybrid, cutoff, and keyword comparison reports. The table above also includes the earlier database-only scores.
