# Repository scripts

This directory owns standalone development tools. Run `just docs-check` from
the repository root to check documentation without modifying it. `just quality`,
CI, and the documentation pre-commit hook use the same checker.

[check_docs.py](check_docs.py) discovers tracked and non-ignored untracked `.md`
files through Git, including repository skills. It checks local link and image
destinations, defined reference links, Markdown heading fragments (including
duplicate headings), and explicit HTML IDs. Fenced code and inline examples do
not contribute links or heading IDs. Percent-encoded paths and fragments are
decoded; external URLs are skipped without network access. File destinations
must exist even when ignored; describe checkout-local inputs as code paths.

Recipe checks inspect inline code and fenced shell examples (`sh`, `shell`,
`bash`, `zsh`, `console`, or no language). They support indentation, shell
prompts, continuations, arguments, variable overrides, and common Just options.
Only the first recipe in each invocation is checked because later words may be
recipe arguments. Recipe names come from `just --no-dotenv --summary`;
documented commands and shell substitutions are never executed.

This is a repository-specific parser, not a Markdown renderer or shell parser.
It does not check HTML links, autolinks, indented code blocks, shell heredocs,
dynamic recipe names, alternate Justfiles, or fragments in non-Markdown files.
Markdown fragments must target a Git-discovered document. Unsupported Just
options and malformed Just shell examples produce diagnostics. Semantic review
still needs to establish that documentation agrees with runtime behavior.

For a disposable tree, use `python scripts/check_docs.py --root PATH` in a Git
checkout with a Justfile. Git discovery uses that checkout even when called from
a hook with an inherited index or worktree override.
`check_documents(root, markdown_paths=..., recipes=...)`
also accepts a controlled document and recipe list without invoking Git or Just.
