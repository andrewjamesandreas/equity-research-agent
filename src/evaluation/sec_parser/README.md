# SEC parser evaluation

Replay the production filing parser and document chunker against checksum-pinned SEC HTML. The evaluation measures recognised Items, placement of filing passages, and the validity of emitted chunk positions. The standalone replay runs offline against the local cache. Checkpoints store the results in local Postgres.

Each check answers one question: is this change worse than live? The baseline is the commit your change started from, its merge-base with `origin/main`. Both sides are scored with this checkout's scorer and labels, as described in [Compare with live](#compare-with-live).

## Record a parser change

After changing the parser, run one local command from the repository root.

```bash
just sec-parser-checkpoint "Describe the parser change"
```

Add `--fetch` on a new machine to download missing pinned filings to the local caches. The checkpoint measures the checkout with the current `sec_document` release in [policies.py](../../app/services/documents/regulatory_filings/policies.py), now `sec_document/v27`. Pass `--policy` to choose another supported release. The base is measured with its own current release.

Apply the local database migrations and run the checkpoint from the repository root. The command first prints and measures the base commit, or reuses its recorded run. It then prints the checkout's Postgres run ID and replays the checkout, including uncommitted changes. It commits training diagnostics first, then aggregate holdout results. Both cohorts use the checksum-pinned local caches. Interrupted runs retain any committed training results. Editing the checkout during the replay fails the run.

The checkpoint compares per-filing training findings with the base and records the verdict in `sec_parser_evaluation_comparisons`. The row holds both run IDs, the target `origin/main`, and the base commit in `baseline_revision`.

Read a saved scorecard by ID:

```bash
just sec-parser-checkpoint --show RUN_ID
```

A filing that gains a finding compared with the base returns status 1 after both cohorts are recorded. The standalone replay below can still export an individual diagnostic report as JSON.

## Compare with live

Each recorded run in `sec_parser_evaluation_runs` carries these labels in its `identity`:

| Label | Meaning |
| --- | --- |
| `revision` and `dirty` | Git commit of the measured parser, and whether uncommitted changes were measured too |
| `scorer_version` | `SCORER_VERSION` in [score.py](score.py) |
| `corpora` | Filings digest of the training and holdout cohorts |
| `policy` | Chunking policy, including its version |
| `tiktoken_version` | Installed tokenizer version |

Two runs are compared only when their scorer version and filings digests match. Saved standalone reports follow the same rule, in [report.py](report.py). Other runs stay as history. A committed revision measured under the same labels is reused instead of replayed, so tidying evaluation code keeps recorded runs valid.

The base is the commit your change started from: the merge-base of `HEAD` with `origin/main`, the branch production runs. The local `main` can lag the remote. The remote tip can include parser changes that landed after your branch was cut, which would be counted as yours. The fork point avoids both. The evaluation reads `origin/main` as last fetched and never fetches. If it is missing, the command stops and asks you to run `git fetch origin`. Fetch before measuring to compare with an up-to-date base.

To measure the base, the evaluation extracts its committed source and installs this checkout's parser evaluation package and [shared evaluation code](../common/README.md) in place of the base's own. The base's parser, chunker and chunking policy are therefore scored by the current scorer and labels. A saved scorecard would go stale when the scorer changed. Replaying an old release commit would break when evaluation modules moved. A recent fork point of `main` shares the current module layout. The cost is one replay of the base whenever it, the scorer version or the filings change.

Raise `SCORER_VERSION` when a change alters `evaluate` or `findings` results for the same parser output. The [pinned scoring test](../../../tests/services/test_sec_parser_evaluation.py) scores fixed parser output, so only a scoring change moves its results. It fails until you update those results and raise the version together.

The Ford and Alphabet parser regression tests always run against short source excerpts. To also exercise a full filing locally, save its original as `.scratch/sec-filing-originals/<accession>/<document_name>`. Each fixture manifest under `tests/fixtures/sec_edgar/<accession>/` gives the SEC URL and checksums for both the original and the excerpt.

## Compare two commits

From the repository root, run:

```bash
just sec-parser-compare --candidate HEAD --base main
```

For a stacked branch, use the parent branch as the base. With no arguments, the command uses the checked-out branch and resolves its native GitHub stack parent or open PR target. For a branch with no published PR, you can set its target locally with `git config branch.<branch>.gh-merge-base <target>`. An explicit `--base` resolves ambiguity. The target commit must exist locally.

The command extracts committed source into temporary directories and scores each revision with its current `sec_document` release. Both sides use the candidate’s scorer, labels and local filing caches. For commits that predate the benchmark, it freezes a copy of the installed benchmark. It reuses a completed run with matching labels before replaying and records both run IDs with the verdict. Changes to working-tree parser files cannot alter the committed parser being measured.

The scorecard shows training and independent holdout totals. Fewer exact holdout outlines or correctly placed passages, or more flagged holdout filings, produce a regression. Exit status is 0 for no regression, 1 for a regression and 2 for an incomplete comparison.

Checkpoints and commit comparisons both store `regression` or `no regression` in `sec_parser_evaluation_comparisons.verdict`, but they answer different questions. A checkpoint's regression means a training filing gained a finding. A commit comparison's means the holdout scorecard got worse. The row does not record which question it answered. `VerdictKind` in [report.py](report.py) names the two rules.

## Local pre-push scorecard

The repository’s tracked [pre-push hook](../../../.githooks/README.md) runs the comparison. To activate the tracked hooks in a new clone, run `just hooks-install` from the repository root. Install project dependencies, apply the database migrations, and make the two existing filing caches available locally before the first measurement.

A push that changes parser or chunker code, the parser releases in `policies.py`, or benchmark code and inputs prints a terminal scorecard. Documentation-only updates and deleted branches skip evaluation. For a first push, the hook checks which files changed on the candidate since it diverged, then compares scores against the target tip. If a stacked push advances the parent too, the child uses that outgoing parent revision. Cached measurements avoid replaying an already measured commit and benchmark.

A **regression** or **evaluation incomplete** message allows the push to proceed. A failure in the hook’s Beads section still stops it. The hook uses local files and Postgres. It can read open PR metadata to identify the target. It never fetches filings or starts GitHub Actions. Set the local target for an unpublished branch with `git config branch.<branch>.gh-merge-base <target>`. Use the manual comparison above to inspect or repeat a result.

## Run the development benchmark separately

From the repository root, fetch the pinned primary documents and compare your checkout with the commit it started from.

```bash
just sec-parser-eval --fetch --compare
```

The first run downloads about 450 MiB of SEC filings into `.scratch/sec-parser-eval/raw`. Subsequent runs use the same bytes offline. Each replay checks the SHA-256. EDGAR sometimes rotates a script URL immediately before the closing body tag. The downloader can restore the captured delivery tag when doing so reproduces the original whole-file checksum exactly. A changed filing body fails verification. If a download is interrupted, repeat the command. The tokenizer may also need network access on first use to populate its encoding cache.

`--compare` replays the base, the merge-base with `origin/main`, with your checkout's scorer and labels on the same filings. It does not use Postgres. The command writes per-filing findings and aggregate counts to `.scratch/sec-parser-eval/report.json`. A comparison exits with status 1 if a filing gains a finding, even if another finding on that filing was resolved. A run without `--compare` exits with status 1 for any finding. Missing or changed input bytes stop the run. A production parser or chunker exception is recorded against its filing.

Each report records the Git revision, parser source hash, scorer version, token settings, tokenizer version, corpus digest, and accessions.

Use `--split incident` for the 15 Apple and Bloom incident cases. `--compare` then replays the same split of the base. To keep a report for later comparisons, use `--write-reference PATH`, then pass that file to `--compare PATH`. A saved report compares only with the same scorer version, corpus digest and split.

## Corpus

| Group | Filings | Selection |
| --- | ---: | --- |
| New development issuers | 90 | 30 companies, with one 10-K, one 10-Q, and one 8-K each |
| Existing Apple filings | 150 | 12 annual, 33 quarterly, and 105 current reports |
| Existing Tesla filings | 162 | Eight annual, 26 quarterly, and 128 current reports |
| Existing Bloom Energy filings | 133 | Eight annual, 24 quarterly, and 101 current reports |
| Additional controls | 2 | Amazon navigation-table and Ford standalone 8-K filings |

The 537 distinct full filings are pinned by CIK, accession, primary document name, and SHA-256. The raw HTML stays outside Git. The [new issuer inventory](heldout.json) records filing dates, SIC, and the reported asset value, date, and source accession. [Existing filings](existing.json) include the Items reported in their submission metadata.

The sampling frame was the SEC's US-GAAP Assets frame for calendar Q2 2025. Size is total reported assets in US dollars, which can differ substantially from market capitalisation. Each band contains ten US-located, ticker-bearing issuers: below $250 million, $250 million to below $10 billion, and at least $10 billion. Candidates were ordered by SHA-256 of `sec-parser-v1:<integer CIK>`. Selection took one issuer per two-digit SIC group within each band, excluded the incident/control issuers and a currency-holding trust, and required all three forms. For each form, selection used the most recent original HTML filing in the 2024–2025 window of the submissions snapshot. The 90 selected reports span 22 two-digit SIC groups. This stratified sample supports regression testing. It does not estimate error prevalence across all SEC filers. [SEC assets frame](https://data.sec.gov/api/xbrl/frames/us-gaap/Assets/USD/CY2025Q2I.json) · [SEC submissions API](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)

## Measure a frozen candidate on the final holdout

Use the 537 development filings, including the original split called `heldout`, to diagnose failures and develop parser changes. Freeze the candidate policy and revision before running the independent final measurement. Repeatedly choosing a candidate from final scores turns this set into development data.

```bash
just sec-parser-eval --final-holdout --fetch
```

The command verifies all 90 primary documents in `.scratch/sec-parser-final/raw` and writes group totals and run provenance to `.scratch/sec-parser-final/report.json`. Check the per-form and per-size denominators. Execution errors return a non-zero status. The development comparison uses the original 537 filings.

The [frozen issuer and filing manifest](final_holdout.json) includes three original HTML forms per issuer. Selection used the same Q2 2025 SEC assets frame and asset bands described above, excluded all 35 development CIKs and Alphabet, and ranked eligible candidates by SHA-256 of `sec-parser-final-v1:<integer CIK>`. Each band has ten different two-digit SIC groups. Each issuer has the latest eligible 10-K, 10-Q, and 8-K from the 2024–2025 submissions window. Membership was selected using SEC metadata before inspecting any parser output.

All 90 filings have independent outline expectations. These come from 60 issuer contents tables, 29 current reports with source passages and matching SEC declarations, and one SEC declaration alone. Eleven of the contents outlines required direct inspection of the printed index, including split tables and number-only Item columns. The 88 source-copied passages cover 60 filings across all three forms and size bands. For annual and quarterly reports with sampled passages, the contents supplies the outline and the body supplies a passage from Risk Factors or Management’s Discussion and Analysis. Labels were prepared from source HTML without running the production parser and have not received a human audit.

## What gets scored

The source labels were reviewed by an assistant independently of production parser output. They have not received an independent human audit. The evaluator chooses the strongest available reference per filing. Reports break down totals by label source, form, size band, and incident/control/held-out/existing split.

- **Body-reviewed.** [Known cases](known.json) and [held-out cases](heldout_labels.json) pin the complete ordered outline and short, source-copied body passages under each expected Item. A probe succeeds when the text occurs in a chunk under that path, with whitespace normalised. Missing probes and probes found only under another Item are reported separately. Short repeated answers such as “None.” provide weaker evidence of placement.
- **Contents.** [Index labels](index_labels.json) record the issuer's printed outline independently of the parser. Order, omissions, extra Items, and repeated paths count. Ambiguous or combined index entries were excluded from this label source. Capstone’s quarterly contents omits Part II Item 4, but the body prints “Mine Safety Disclosures” and “Not applicable.” Its reviewed body outline therefore includes the Item.
- **Submission Items.** For other 8-Ks, the evaluator compares the recovered Item set with the Items declared in SEC submission metadata. Membership is scored without an ordering requirement. Disagreement warrants inspection of the filing.
- **Structure only.** Without an independent outline, only emitted structural properties are checked. A successful structural check cannot establish section recall or passage placement.

All cases check for empty output, repeated section paths, duplicate chunk positions, content hashes, and exact character slices against the parsed section text. A duplicate path is always a finding. When sections repeat a path, offset validation accepts a matching slice from any occurrence. The review probes supply the independent evidence for whether text reached its intended section. Outline recovery uses the number of expected Items as its denominator. Passage placement uses the number of labelled probes. Exact outlines are counted only for filings with outline labels.

Each filing runs through production's unguarded `parse_and_chunk`, the sequence the chunking service uses before its usability checks. Empty output and duplicate positions therefore reach the scorer instead of failing the filing. See [Parse and chunk a filing](../../app/services/documents/README.md#parse-and-chunk-a-filing).

The parser runs before the chunker. A filing can therefore have valid token lengths and offsets while its passages are attached to the wrong Item. Retrieval quality and downstream answer quality are measured separately.

## Which file does what

| File | Owns |
| --- | --- |
| [checkpoint.py](checkpoint.py) | `just sec-parser-checkpoint`: measures the checkout against live and records both runs |
| [comparison.py](comparison.py) | `just sec-parser-compare`: compares two commits and prints the holdout scorecard |
| [pre_push.py](pre_push.py) | The advisory scorecard the pre-push hook prints for branches that change parser inputs |
| [run.py](run.py) | `just sec-parser-eval`: the standalone replay, and `measure`, which scores one cohort |
| [score.py](score.py) | Scoring one filing's parser output against its labels, and `SCORER_VERSION` |
| [report.py](report.py) | The typed cohort report, the comparability rule, per-filing comparison, and verdicts |
| [provenance.py](provenance.py) | The labels on every cohort report and recorded run |
| [runs.py](runs.py) | Recording runs and comparisons in Postgres, reusing saved runs, and printing a run |
| [corpus.py](corpus.py) | Filings, labels, the two cohorts and their local caches, and checksum-verified downloads |
| [revisions.py](revisions.py) | Extracting a commit, installing this harness into it, and running the snapshot worker |
| [snapshot_worker.py](snapshot_worker.py) | The command the harness runs inside an extracted commit |
| [git_targets.py](git_targets.py) | The live base and a branch's merge target |

The JSON files hold the pinned filings and their labels, described in [Corpus](#corpus) and [What gets scored](#what-gets-scored).

## Results

Dated results for retired releases are in [SEC parser evaluation results](evals.md).
