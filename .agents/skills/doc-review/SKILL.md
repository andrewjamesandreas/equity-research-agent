---
name: doc-review
description: Create, update, or review this repository's documentation using its style guide. Use Full Review for an explicit coverage and clarity audit; use Targeted Update for new guides, focused edits, or documentation affected by code changes.
---

# Documentation review

Before creating, editing, or reviewing documentation, read the repository
[documentation style guide](../../../docs/style-guide.md). Apply it in both
modes, including its UK English conventions and accuracy rules.

Keep documentation accurate, concise, and easy to traverse. Prefer a direct
explanation, a small table, or a short code example only when it clarifies a
real contract. Do not add filler, generic process prose, duplicate source code,
or unrelated links.

## Modes

### Full Review

Use only when the user explicitly asks for a documentation review, audit, or
coverage assessment.

1. Discover the repository structure: root README, `docs/` index, package
   READMEs, public entry points, and major source boundaries.
2. Plan coverage: identify gaps, stale guidance, duplication, and the owning
   document for each concern.
3. Write or revise the necessary documentation, starting with the smallest
   owning guide.
4. Update the root README when setup, the system map, or the starting path has
   changed.

### Targeted Update

Use for new guides, focused prose edits, documentation affected by code changes,
or a documentation hook request. Keep work within the requested scope.

1. Identify what changed and its documented boundary:

    ```bash
    .agents/hooks/documentation_review.sh --affected-docs
    ```

2. Read the requested documents and the relevant component guides. For code
   changes, use the returned candidates; verify behavioural claims against the
   implementation.
3. Update the smallest affected section, or create the owning guide when none
   exists. If no documentation change is needed, say so explicitly.
4. After affected documentation edits, run `just docs-check` and resolve its
   local link, anchor, and Just recipe diagnostics.
5. Record the review decision before staging:

    ```bash
    .agents/hooks/documentation_review.sh --complete-review
    ```

## Documentation rules

- Keep the layers distinct: root README for quick start, `docs/` for
  cross-module concepts, and package guides for local implementation detail.
- Update a changed area's README. Add a README for every new directory; state
  its purpose and ownership.
- Update architecture guides for significant boundary, dependency-direction, or
  lifecycle changes. Update the root README when setup, the system map, or the
  starting path changes.
- Keep type hints and docstrings current on modified or added functions and
  classes. Use Google-style docstrings for non-obvious behaviour:

  ```python
  def resolve_cik(ticker: str) -> int:
      """Resolve a listed ticker to its canonical SEC CIK.

      Args:
          ticker: Exchange ticker supplied by the caller.

      Returns:
          The integer SEC Central Index Key.
      """
  ```

- Let test names state purpose. Use a test docstring only for non-obvious
  context, and keep it to one line.
- Lead with purpose and ownership. State invariants and boundaries before code
  maps.
- Link to source rather than reproducing exhaustive field lists or module code.
- Use the repository's domain terms from `GLOSSARY.md`.
- Keep each guide task-oriented. A reader should be able to stop once they have
  reached the owning document or source seam.
- Do not pad documentation with facts obvious from the code.

## What good documentation answers

| Question | Answer with |
| --- | --- |
| What does this do? | A clear, concise summary. |
| How does it fit? | Its architectural position and boundaries. |
| How is it used? | Commands or run instructions using repository conventions. |
| What should change authors know? | Dependencies, configuration, and non-obvious gotchas. |

## Quality checklist

- New and changed prose follows the documentation style guide.
- A reader unfamiliar with the code can understand the summary.
- Mermaid diagrams render correctly.
- There is no placeholder text.
- File references resolve.
- Documentation is neither duplicated nor redundant.

## Finish

After documentation edits in either mode, run `just docs-check`. This read-only
check validates local links, anchors, and documented Just recipes; semantic
review must still establish that prose agrees with runtime architecture.
Review new and changed prose against the style guide before reporting completion.
Report the boundaries reviewed and the guides changed, or state that no
documentation change was required. Report any claims that could not be verified.
