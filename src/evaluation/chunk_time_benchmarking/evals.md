# Chunking benchmark history

Both trials split the same Google 2025 10-K (accession `0001652044-26-000018`) into chunks of at most 800 tokens with up to 100 tokens of overlap. The change was how the chunker found the end of each chunk. The new method estimated that 800 tokens would occupy about 3,200 UTF-8 bytes, then used the actual `cl100k_base` token count to enforce the limit. [Chunker implementation](../../app/services/documents/sec_edgar/chunker.py)

| Result first recorded (UTC) | How the chunker chose where to split | Parse time | Chunking time | Sections finished | Chunks emitted | Outcome |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 31 August 2026 17:01:15 | Counted tokens from the chunk start to every remaining block end. If no block fit, it tested sentence and word boundaries across the rest of the section. | 0.435 s | 600.005 s | 11/23 | 59 | Timed out in Item 8. [Report](results/google_2025_10k_exhaustive.json) · `f8d6ea5` |
| 31 August 2026 17:30:01 | Estimated the end at four bytes per token. From a nearby block end, it checked exact counts and moved backwards or forwards to find a split within 800 tokens. Oversized blocks used the same local search inside the block. | 0.446 s | 1.965 s | 23/23 | 137 | Completed the filing. [Report](results/google_2025_10k_streaming.json) · `9124e5d` |

The [benchmark](benchmark_google_10k_chunking.py) used Python’s performance counter to time parsing and chunking separately on a 2,616,499-byte filing. Both runs used CPython 3.12.12 and tiktoken 0.12.0. The timeout gives a lower bound on the original method’s full-file runtime.

The JSON files record elapsed seconds only. The calendar dates and times above come from the Git commits that first recorded the results. This local timing benchmark uses no LLM judge or database run ID.
