"""Tests that run git leave the repository of an invoking Git hook untouched."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
# Runs git init, add, commit, clone and fetch with the inherited environment.
GIT_RUNNING_TEST = (
    "tests/deploy/test_release_entrypoint.py"
    "::test_entrypoint_checks_out_and_runs_that_tags_own_release"
)


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *args],
        env={"PATH": os.environ["PATH"], "HOME": str(repository)},
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _state(repository: Path) -> tuple[str, str, bytes]:
    git_dir = repository / ".git"
    return (
        _git(repository, "for-each-ref"),
        (git_dir / "config").read_text(),
        (git_dir / "index").read_bytes(),
    )


def test_git_running_tests_ignore_a_hooks_git_dir(tmp_path):
    decoy = tmp_path / "decoy"
    _git(tmp_path, "init", "-q", "-b", "main", str(decoy))
    (decoy / "kept.txt").write_text("kept\n")
    _git(decoy, "add", "kept.txt")
    _git(decoy, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    before = _state(decoy)

    # Git exports GIT_DIR to a hook that runs in a worktree.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            GIT_RUNNING_TEST,
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        cwd=ROOT,
        env={**os.environ, "GIT_DIR": str(decoy / ".git")},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _state(decoy) == before
