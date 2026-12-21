import io

from evaluation.sec_parser import pre_push


def test_tag_and_deleted_branch_updates_skip_evaluation():
    zero = "0" * 40
    old = "a" * 40
    updates = f"(delete) {zero} refs/heads/removed {old}\nrefs/tags/v1 {old} refs/tags/v1 {zero}\n"
    assert pre_push.advise(io.StringIO(updates), "origin") == 0


def test_first_stacked_push_checks_only_relevant_refs_and_uses_the_outgoing_parent(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import json
    import subprocess

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Local parser test")
    git("config", "user.email", "parser@example.test")
    git("config", "core.hooksPath", "/dev/null")

    def change(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git("add", ".")
        git("commit", "-qm", content)
        return git("rev-parse", "HEAD")

    base = change(tmp_path / "README.md", "base")
    git("checkout", "-qb", "parent")
    parser = tmp_path / "src/app/services/documents/sec_edgar/filing_parsers.py"
    middle = change(parser, "parent")
    git("checkout", "-qb", "top")
    candidate = change(parser, "top")
    docs_only = change(tmp_path / "README.md", "unrelated")
    git("branch", "-f", "parent", base)
    (tmp_path / ".git/gh-stack").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "stacks": [
                    {
                        "trunk": {"branch": "main"},
                        "branches": [{"branch": "parent"}, {"branch": "top"}],
                    }
                ],
            }
        )
    )
    git("checkout", "-qb", "docs-diverged", base)
    only_docs = change(tmp_path / "README.md", "docs-only first push")
    git("branch", "-f", "main", middle)
    calls = []
    monkeypatch.setattr(
        pre_push, "show_comparison", lambda head, target: calls.append((head, target))
    )
    zero = "0" * 40
    updates = [
        f"refs/heads/top {candidate} refs/heads/top {zero}",
        f"refs/heads/parent {middle} refs/heads/parent {base}",
        f"refs/heads/docs {docs_only} refs/heads/docs {candidate}",
    ]

    assert pre_push.advise(updates, "origin") == 0
    # The parent delta is based on the outgoing ref, even if the target now
    # contains the same commit. A docs-only branch diverged before that change.
    assert calls == [(candidate, ("parent", middle)), (middle, ("main", middle))]
    import os

    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert (
        pre_push.advise(
            [f"refs/heads/top {candidate} refs/heads/published-top {zero}"], "origin"
        )
        == 0
    )
    assert calls[-1] == (candidate, ("parent", base))
    monkeypatch.setattr(
        pre_push, "target_branch", lambda *args: pre_push.MergeTarget("main", middle)
    )
    assert (
        pre_push.advise(
            [f"refs/heads/docs-diverged {only_docs} refs/heads/docs-diverged {zero}"],
            "origin",
        )
        == 0
    )
    assert len(calls) == 3


def test_unavailable_local_input_warns_and_leaves_the_push_advisory(
    monkeypatch, capsys
):
    monkeypatch.setattr(pre_push, "relevant_changes", lambda *args: True)
    monkeypatch.setattr(
        pre_push, "target_branch", lambda *args: pre_push.MergeTarget("main", "base")
    )
    monkeypatch.setattr(pre_push, "commit", lambda ref: "b" * 40)

    def unavailable(*args):
        raise FileNotFoundError("cached SEC filing missing")

    monkeypatch.setattr(pre_push, "show_comparison", unavailable)

    assert pre_push.advise(["refs/heads/topic abc refs/heads/topic def"], "origin") == 0
    assert "INCOMPLETE for topic: cached SEC filing missing" in capsys.readouterr().err


def test_existing_beads_hook_sees_all_refs_and_its_failure_still_stops_the_push(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import os
    from pathlib import Path
    import subprocess

    hook = Path(__file__).resolve().parents[2] / ".githooks/pre-push"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    bd = binaries / "bd"
    bd.write_text('#!/bin/sh\ncat > beads-input\nexit "$BEADS_TEST_EXIT"\n')
    bd.chmod(0o755)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\ncat > parser-input\n")
    python.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binaries}:{os.environ['PATH']}")
    refs = "refs/heads/a aaa refs/heads/a bbb\nrefs/heads/b ccc refs/heads/b ddd\n"

    monkeypatch.setenv("BEADS_TEST_EXIT", "19")
    fail = subprocess.run([hook, "origin", "local"], input=refs, text=True)
    assert fail.returncode == 19
    assert (tmp_path / "beads-input").read_text() == refs
    assert not (tmp_path / "parser-input").exists()

    monkeypatch.setenv("BEADS_TEST_EXIT", "0")
    subprocess.run([hook, "origin", "local"], input=refs, text=True, check=True)
    assert (tmp_path / "parser-input").read_text() == refs
