# SEC parser evaluation results

These dated results measured parser releases that have since been retired. Only `sec_document/v27` can be replayed now, so they cannot be reproduced. For how filings are labelled and scored, see [What gets scored](README.md#what-gets-scored).

## Development corpus under v22 and v24

On 29 November 2026, both policies ran on the same 537 verified documents at parser revision `df598a23aa51`. The figures below use the independent outline and body labels. Structural-only filings contribute to the empty-output and offset checks.

| Cohort | Exact outlines v22 | Exact outlines v24 | Placed probes v22 | Placed probes v24 |
| --- | ---: | ---: | ---: | ---: |
| Entire corpus | 316/458 | 333/458 | 338/531 | 518/531 |
| Known incidents | 0/15 | 15/15 | 11/168 | 168/168 |
| Known controls | 22/22 | 22/22 | 225/225 | 225/225 |
| 30 new issuers | 43/87 | 45/87 | 102/138 | 125/138 |
| Small asset band | 4/29 | 6/29 | 24/55 | 42/55 |
| Middle asset band | 18/29 | 18/29 | 42/42 | 42/42 |
| Large asset band | 21/29 | 21/29 | 36/41 | 41/41 |

The v24 policy produced empty output for 100/537 filings, compared with 138/537 under v22. It emitted 9 duplicate chunk positions. All 26,482 emitted chunks matched a source section slice. Of 2,097 labelled Items, it recovered 1,656. 13 of the 531 labelled passages were missing from all emitted chunks.

The comparison also identified three quarterly reports where v24 lost Part I Item 1: Cisco, Ashford Hospitality Trust, and Matador Resources. Each prints an unaudited qualifier in its financial-statements heading. Beads `investment-agent-7t2` tracks these cases. `investment-agent-iah` tracks verified empty annual and current reports, including Encision.

## Annual and current report recovery under v25

The 29 November 2026 replay used the same 537 development filings and frozen scorer as v24. V25 recovered sections in all 73 previously empty 8-Ks and all 26 previously empty 10-Ks. The one remaining empty filing is a Northann 10-Q. All 33 Apple quarterly reports retained their 11 expected Items.

| Development measure | v24 | v25 |
| --- | ---: | ---: |
| Filings with findings | 142/537 | 23/537 |
| Exact labelled outlines | 333/458 | 436/458 |
| Correctly placed source passages | 518/531 | 527/531 |
| Duplicate chunk positions | 9 | 5 |
| Verified chunk offsets | 26,482/26,482 | 35,377/35,377 |

No accession gained a finding. Six annual filings omit a standalone section for the reserved Item 6, and two Bloom 8-Ks have differences between their printed and declared Items. The remaining 15 flagged filings are quarterly reports. The final holdout is scored separately.

## Training and independent test scores

On 29 November 2026, the local checkpoint replayed v24 and v25 on the same verified inputs for each cohort. A filing is flagged when it has at least one detected problem. Exact outlines count only filings with an independent outline. Passage placement counts labelled passages found under the expected Item.

| Cohort and policy | Flagged filings ↓ | Exact outlines ↑ | Correctly placed passages ↑ | Empty filings ↓ |
| --- | ---: | ---: | ---: | ---: |
| Training, v24 | 142/537 | 333/458 | 518/531 | 100/537 |
| Training, v25 | 23/537 | 436/458 | 527/531 | 1/537 |
| Independent test, v24 | 35/90 | 56/90 | 66/88 | 14/90 |
| Independent test, v25 | 24/90 | 66/90 | 82/88 | 0/90 |

V25 improved exact outline recovery on the independent test from 62.2% to 73.3%. Its test findings covered 11 of 30 annual reports, 11 of 30 quarterly reports and two of 30 current reports. All four runs completed with zero execution errors. They predate the Postgres checkpoints and were saved as local checkpoint directories `20261129T102601324958Z` (v24) and `20261129T102617763003Z` (v25), which are no longer kept.
