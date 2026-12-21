"""Resolve local Git revisions and the intended merge target of a parser change."""

import json
from pathlib import Path
import subprocess
from typing import NamedTuple

# Production runs this remote branch, so changes are measured against it.
LIVE_TARGET = "origin/main"


def git(*args: str) -> str:
    """Run a Git command and return its stripped output."""
    return subprocess.check_output(["git", *args], text=True).strip()


def commit(ref: str) -> str:
    """Resolve a ref to its commit, preferring a branch to a tag of the same name."""
    if (
        not ref.startswith("refs/")
        and subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/" + ref]
        ).returncode
        == 0
    ):
        ref = "refs/heads/" + ref
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def live_base(head: str = "HEAD") -> str:
    """Return the commit a change started from: its merge-base with `origin/main`.

    The local `main` can lag the remote, and the remote tip can include parser
    changes that landed after the branch was cut. The fork point has neither
    problem. The remote ref is read as fetched; this never fetches.

    Raises:
        ValueError: `origin/main` is missing locally or shares no history with
            `head`.
    """
    ref = f"refs/remotes/{LIVE_TARGET}"
    try:
        return git("merge-base", head, ref)
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f"Cannot find the merge-base of {head} with {LIVE_TARGET}. "
            "Run `git fetch origin`, then retry."
        ) from exc


class MergeTarget(NamedTuple):
    """The branch a change will merge into, and the commit to compare it with."""

    name: str
    ref: str


def branch_ref(name: str, remote: str) -> str:
    """Return the local branch ref if it exists, else the remote-tracking one."""
    if name.startswith("refs/"):
        return name
    local = f"refs/heads/{name}"
    tracking = f"refs/remotes/{remote}/{name}"
    for ref in (local, tracking):
        if (
            subprocess.run(["git", "show-ref", "--verify", "--quiet", ref]).returncode
            == 0
        ):
            return ref
    return local


def target_branch(
    branch: str, remote: str = "origin", published_branch: str | None = None
) -> MergeTarget:
    """Use a configured local target, native stack parent, or published PR base."""
    configured = subprocess.run(
        ["git", "config", "--get", f"branch.{branch}.gh-merge-base"],
        text=True,
        capture_output=True,
    )
    stack_file = Path(git("rev-parse", "--git-common-dir")) / "gh-stack"
    parents = set()
    published = False
    if stack_file.is_file():
        stacks = json.loads(stack_file.read_text())
        if stacks.get("schemaVersion") != 1:
            raise ValueError("Unknown local stack format. Supply --base.")
        for stack in stacks["stacks"]:
            parent = stack["trunk"]["branch"]
            for entry in stack["branches"]:
                if entry["branch"] == branch:
                    parents.add(parent)
                    published |= bool(entry.get("pullRequest"))
                parent = entry["branch"]
    if len(parents) > 1:
        raise ValueError(f"Ambiguous stack parent for {branch}. Supply --base.")
    preferred = configured.stdout.strip() if configured.returncode == 0 else ""
    if parents:
        parent = parents.pop()
        if preferred and preferred.removeprefix("refs/heads/") != parent:
            raise ValueError(
                f"Local base {preferred} disagrees with stack parent {parent}. Supply --base."
            )
        preferred = parent
        if not published and (not published_branch or published_branch == branch):
            return MergeTarget(parent, branch_ref(parent, remote))
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                published_branch or branch,
                "--json",
                "baseRefName,baseRefOid,state",
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        result = None
    if result and result.returncode == 0:
        pr = json.loads(result.stdout)
        if pr["state"] == "OPEN":
            if preferred and preferred.removeprefix("refs/heads/") != pr["baseRefName"]:
                raise ValueError(
                    f"Local base {preferred} disagrees with PR target {pr['baseRefName']}. Supply --base."
                )
            return MergeTarget(pr["baseRefName"], pr["baseRefOid"])
    if preferred:
        return MergeTarget(preferred, branch_ref(preferred, remote))
    raise ValueError(
        f"Unknown PR target for {branch}. Supply --base or set branch.{branch}.gh-merge-base."
    )
