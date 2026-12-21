# Repository task routing

When the user asks a question, answer it and wait for approval before you edit
code. A direct instruction to make a change is that approval.

- For implementation or debugging, select the task's owning guide from the
  [architecture index](docs/README.md#start-here). It routes assessment,
  memo synthesis, SEC evaluation, and other capability changes. Read a package
  README only when that guide routes you to it. The
  [user flow](docs/user-flow.md) explains memo execution from end to end.
- When interpreting or changing domain terms, read [GLOSSARY.md](GLOSSARY.md).
  Use its defined terms consistently in code, tests, and user-facing output.
- When running setup, quality checks, tests, or evaluations, consult the
  [Justfile](Justfile) for available recipes and the [test guide](tests/README.md)
  for test selection and fixture prerequisites.
- For new documentation, edits, or documentation reviews, use
  [doc-review](.agents/skills/doc-review/SKILL.md). It requires the repository's
  [documentation style guide](docs/style-guide.md).
- When creating, editing, or reviewing Python, use
  [python-dev-guidelines](.agents/skills/python-dev-guidelines/SKILL.md) and the
  references it selects.

Follow the selected guide's file reference or change-point table. Locate the
relevant symbol within that package, then read the section needed for the task.
Use the guide's source links when following a seam across packages.

Batch independent reads when useful, keeping their aggregate output within the
requested result budget. If a read reports truncation, split it into smaller
files or line ranges and read the omitted sections needed for the task before
relying on them.

When you apply a skill on your own initiative, name it in one line before you
start, for example: "Using `python-dev-guidelines` for this Python change."

## Delivery workflow

- For idea refinement, use `grill-with-docs` when available and preserve its
  agreed design decisions in repository documentation.

## Git policy

Do not commit or push without explicit user authorization. At handoff, report
changed files, validation, and suggested next commands.
