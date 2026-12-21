# SEC extraction benchmarks

This directory holds the tracked inputs for
[SEC extraction quality](../README.md): reviewed fixtures, their review
records, token prices, and frozen evaluation envelopes. The extraction package
owns them; production never reads them. `BENCHMARKS_DIR` in
[fixtures.py](../fixtures.py) locates this directory, so the command defaults
work from any working directory.

| File | What it is | Used by |
| --- | --- | --- |
| [fixtures.yaml](fixtures.yaml) | Nine synthetic cases; the default benchmark | `--fixtures` default |
| [fixtures-real.yaml](fixtures-real.yaml) | Six frozen real filing cases | `--fixtures` |
| [fixtures-real-review.json](fixtures-real-review.json) | Second review record for `fixtures-real.yaml` | Frozen with each run |
| [fixtures-real-expanded.yaml](fixtures-real-expanded.yaml) | 36 frozen real filing cases, including the six above | `--fixtures` |
| [fixtures-real-expanded-review.json](fixtures-real-expanded-review.json) | Review record for the expanded cases | Frozen with each run |
| [prices.yaml](prices.yaml) | GPT-6 Luna token prices, model identity and source | `--prices` default; `prompt-preflight` |
| [span-12-control.yaml](span-12-control.yaml) | Span-12 control envelope and judge rubric | `--configuration`; `prompt-preflight` |
| [span-12-signed-change.yaml](span-12-signed-change.yaml) | Span-12 signed-change prompt envelope | `--configuration`; `prompt-preflight` |
| [smoke-span-ids.yaml](smoke-span-ids.yaml) | Earlier smoke envelope; pins the retired v1 grader, so it loads but cannot run | Reference only |

A review record sits next to its fixture and is named `<stem>-review.json`.
A new run freezes it automatically; see
[Freeze a fixture's review record](../README.md#freeze-a-fixtures-review-record).
The Span-12 fixture and prepared inputs are not tracked here. They come from the
owner's [pinned archive](../README.md#preflight-the-portable-12-case-span-benchmark).

Runs record each input file's content checksum, not only its path. Editing a
fixture or review record makes later runs fail a paired comparison with earlier
ones, and an envelope rejects a fixture set whose digest differs from its pin.
