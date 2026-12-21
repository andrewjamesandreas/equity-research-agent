# Shared evaluation code

This package holds the plumbing every evaluation needs and no evaluation's own
rules. Each evaluation keeps its run records, reports, comparisons, and command
line. Import-linter stops this package from importing any evaluation.

| Module | Use it to |
| --- | --- |
| [output.py](output.py) | Write a JSON or YAML report, or downloaded bytes, so that readers never see a partial file. A failed write keeps the previous contents. |
| [provenance.py](provenance.py) | Label a run with its Git commit and installed package versions, hash a source file, and refuse to repeat a run whose saved package versions differ from those installed. `spaced_ascii_json_digest` hashes a parser or retrieval run identity in the encoding its saved runs use. |
| [db.py](db.py) | Open a database session that fails after a 4-second statement or a 2-second lock wait on PostgreSQL, rather than stalling. |

## Choose a revision label

`git_revision` returns `GIT_COMMIT_SHA` when it is set, then the checkout's
commit, then nothing. Use it to label a run that can start from a deployed image.
`checkout_revision` always reads the checkout and fails outside one. The parser
evaluation uses it because each run's label must match the working tree that
the run measured.

## Install with the parser evaluation

The parser evaluation measures older commits by installing the current parser
evaluation package in an extracted copy of that commit. It installs this
package with it, so a commit from before this package existed can still be
measured. See [Compare with live](../sec_parser/README.md#compare-with-live).
