"""Print an advisory parser scorecard for relevant local branch updates."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import subprocess
import sys
from typing import NamedTuple

from evaluation.sec_parser.git_targets import (
    MergeTarget,
    commit,
    git,
    target_branch,
)

EVALUATOR = "src/evaluation/sec_parser"
# Parser inputs: the parser, the chunker, the release policies and the benchmark.
WATCHED = (
    "src/app/services/documents/sec_edgar/filing_parsers.py",
    "src/app/services/documents/sec_edgar/chunker.py",
    "src/app/services/documents/regulatory_filings/policies.py",
    f":(glob){EVALUATOR}/**/*.py",
    f":(glob){EVALUATOR}/**/*.json",
)


class BranchUpdate(NamedTuple):
    """One pushed branch, as Git's pre-push hook reports it."""

    local: str
    branch: str
    head: str
    old: str

    @property
    def deleted(self) -> bool:
        return not self.head.strip("0")

    @property
    def first(self) -> bool:
        """Whether the remote branch does not exist yet."""
        return not self.old.strip("0")


def relevant_changes(old: str, head: str) -> bool:
    """Whether parser, chunker, policy or benchmark inputs differ between two commits."""
    diff = subprocess.run(
        ["git", "diff", "--quiet", "--no-ext-diff", old, head, "--", *WATCHED]
    )
    if diff.returncode > 1 or diff.returncode < 0:
        raise ValueError(f"Cannot inspect changes between {old} and {head}")
    return diff.returncode == 1


def new_branch_has_parser_commits(head: str, remote: str) -> bool:
    """Identify outgoing parser changes when a first push has no resolvable target."""
    return bool(
        subprocess.check_output(
            [
                "git",
                "rev-list",
                "--max-count=1",
                head,
                "--not",
                f"--remotes={remote}",
                "--",
                *WATCHED,
            ]
        ).strip()
    )


def show_comparison(head: str, target: MergeTarget) -> None:
    """Compare a pushed commit with its target and print the scorecard."""
    # Ordinary pushes need only Git and the standard library.
    from evaluation.sec_parser.comparison import (
        compare_to_target,
    )

    compare_to_target(head, target)


def advise(lines: Iterable[str], remote: str) -> int:
    """Print a scorecard for each pushed branch that changes parser inputs.

    Always returns 0: the scorecard is advisory, so failures never stop the push.
    """
    updates = _branch_updates(lines)
    outgoing = {update.branch: update.head for update in updates}
    checked: set[tuple[str, str]] = set()
    for update in updates:
        if update.deleted:
            continue
        try:
            target = _comparison_target(update, remote, outgoing)
            if target is None or (update.head, target.ref) in checked:
                continue
            checked.add((update.head, target.ref))
            print(
                f"Checking local parser for {update.branch} against {target.name}",
                flush=True,
            )
            show_comparison(update.head, target)
        except Exception as exc:
            # Advisory boundary. Existing Beads failures are handled by Git's hook.
            print(
                f"Parser evaluation INCOMPLETE for {update.branch}: {exc}. Push continues.",
                file=sys.stderr,
            )
    return 0


def _branch_updates(lines: Iterable[str]) -> list[BranchUpdate]:
    updates = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            if fields:
                print(
                    "Parser evaluation INCOMPLETE: malformed Git ref update. Push continues.",
                    file=sys.stderr,
                )
            continue
        local_ref, head, remote_ref, old = fields
        if not remote_ref.startswith("refs/heads/"):
            continue
        branch = remote_ref.removeprefix("refs/heads/")
        local = (
            local_ref.removeprefix("refs/heads/")
            if local_ref.startswith("refs/heads/")
            else branch
        )
        updates.append(BranchUpdate(local, branch, head, old))
    return updates


def _comparison_target(
    update: BranchUpdate, remote: str, outgoing: Mapping[str, str]
) -> MergeTarget | None:
    """Return the target to compare with, or None if no parser input changed.

    A stacked push may advance its own target, so `outgoing` heads win.
    """
    if not update.first and not relevant_changes(update.old, update.head):
        return None
    try:
        target = target_branch(update.local, remote, update.branch)
    except ValueError:
        if update.first and not new_branch_has_parser_commits(update.head, remote):
            return None
        raise
    parent = target.name.removeprefix("refs/heads/")
    base = outgoing.get(parent, target.ref)
    if not base.strip("0"):
        raise ValueError(f"The target branch {parent} is being deleted")
    base = commit(base)
    if update.first and not relevant_changes(
        git("merge-base", base, update.head), update.head
    ):
        return None
    return MergeTarget(target.name, base)


if __name__ == "__main__":
    raise SystemExit(advise(sys.stdin, sys.argv[1]))
