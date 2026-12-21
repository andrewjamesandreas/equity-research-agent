# Git hooks

This folder holds the repository's tracked Git hooks. Git runs them only after
you point its hooks path here. Run this once per clone; worktrees share the
setting:

```bash
just hooks-install
```

The recipe runs `git config core.hooksPath .githooks`. Confirm the active
folder with `git config --get core.hooksPath`.

| Hook | Runs |
| --- | --- |
| `pre-commit` | The checks in [.pre-commit-config.yaml](../.pre-commit-config.yaml) |
| `pre-push` | The advisory [SEC parser scorecard](../src/evaluation/sec_parser/README.md#local-pre-push-scorecard) |
| `prepare-commit-msg`, `post-checkout`, `post-merge` | Beads tracker integration only |

## Beads integration

Each hook contains a section between `BEGIN BEADS INTEGRATION` and
`END BEADS INTEGRATION` markers. It calls `bd hooks run <hook>` when the `bd`
command is installed and does nothing otherwise. A Beads failure still stops
a commit or push. Keep the markers: `bd` manages only the text between them.

`bd` follows `core.hooksPath`, so `bd hooks list` checks this folder. Avoid
these commands, which point Git at a different folder:

- `bd hooks install --beads` sets the path to `.beads/hooks`.
- `bd hooks install --shared` sets the path to `.beads-hooks`.

If either runs, run `just hooks-install` again.
