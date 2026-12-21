# Chunking time benchmarks

`benchmark_google_10k_chunking.py` measures parser and chunker wall-clock time
separately against the full Google 2025 10-K. Store the original at
`.scratch/sec-filing-originals/0001652044-26-000018/goog-20251231.htm`.
The benchmark verifies its checksum against the [filing manifest](../../../tests/fixtures/sec_edgar/0001652044-26-000018/manifest.json), which includes its SEC download URL.

The [chunking benchmark history](evals.md) records both boundary searches,
their timings, and how far each run progressed.

Install dependencies before running. Database, object storage and
model-provider calls are not required. Run from the repository root:

```bash
just chunk-time-benchmark
```

The command writes its result to
`.scratch/chunk-time-benchmarking/google_2025_10k.json` and prints it. Use
`--output PATH` to write elsewhere. Chunking stops after 600 seconds by default;
set another limit with `--chunk-timeout-seconds`.

Results record the fixture checksum, policy, runtime versions, timings, and
chunk-output metadata. Wall-clock values are comparison evidence, not CI
thresholds.

## What gets timed

The benchmark times the two halves of production's `parse_and_chunk` in
[chunker.py](../../app/services/documents/sec_edgar/chunker.py) separately.
Parsing uses the current filing parser. Chunking runs one section at a time,
so a timeout records how far it got. Like production, it attaches citation
spans to each chunk. The recorded trials predate citation spans, so new
chunking times are not directly comparable with them.

The policy splits at 800 tokens with 100 tokens of overlap, the settings of
the recorded trials. Those trials ran under production's `sec_document` v1
policy, so their results record `policy_id: sec_document`. That policy has
since been retired. The benchmark now keeps the same settings under its own
`chunk-time-benchmark` label. Chunk IDs include the policy label, so
`chunk_id_digest_sha256` differs from the recorded results even when the
chunks are the same.

## Exhaustive boundary search

For each chunk, this approach counts tokens up to every remaining block end in
the filing section. When a whole block cannot fit, it tests sentence and word
boundaries across the rest of the section.

See [exhaustive result](results/google_2025_10k_exhaustive.json).

## Streaming boundary search

At four UTF-8 bytes per token, the chunker estimates that 800 tokens will occupy
about 3,200 bytes. It starts at a nearby block end and uses exact token counts
to move backwards or forwards until it finds a split within the limit.
Oversized blocks use the same local search. An exact binary search sets the overlap.

See [streaming result](results/google_2025_10k_streaming.json).
