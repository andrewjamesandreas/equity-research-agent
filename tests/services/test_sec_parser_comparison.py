import pytest

from evaluation.sec_parser.comparison import scorecard
from evaluation.sec_parser.report import VerdictKind


def test_one_lost_holdout_outline_warns_even_when_training_improves():
    def scores(exact):
        return {
            "filings": 90,
            "with_findings": 20,
            "outline_labelled": 90,
            "exact_outlines": exact,
            "expected_probes": 88,
            "placed_probes": 82,
        }

    verdict, lines = scorecard(
        {"training": scores(60), "test": scores(66)},
        {"training": scores(64), "test": scores(65)},
    )
    assert verdict.regression
    assert verdict.kind is VerdictKind.WORSE_HOLDOUT_SCORECARD
    assert "66/90 -> 65/90" in "\n".join(lines)


def test_stack_parent_is_used_even_when_the_feature_has_its_own_tracking_branch(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import json
    import subprocess
    from evaluation.sec_parser.comparison import (
        target_branch,
    )

    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "config", "branch.top.merge", "refs/heads/top"], check=True)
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
    assert target_branch("parent").ref == "refs/heads/main"
    assert target_branch("top").ref == "refs/heads/parent"

    subprocess.run(["git", "config", "branch.top.gh-merge-base", "main"], check=True)
    with pytest.raises(ValueError, match="disagrees"):
        target_branch("top")


def test_archived_revision_ignores_dirty_source_and_preserves_checkout(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import subprocess
    from evaluation.sec_parser.git_targets import commit
    from evaluation.sec_parser.revisions import snapshot

    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    source = tmp_path / "src/parser.py"
    source.parent.mkdir()
    source.write_text("committed parser")
    subprocess.run(["git", "add", "src"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Parser test",
            "-c",
            "user.email=parser@example.test",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "initial",
        ],
        check=True,
    )
    source.write_text("dirty parser")

    with snapshot(commit("HEAD")) as archived:
        assert (archived / "src/parser.py").read_text() == "committed parser"
    assert source.read_text() == "dirty parser"


def test_harness_brings_the_shared_evaluation_code_into_an_older_revision(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import subprocess
    from evaluation.sec_parser.git_targets import commit
    from evaluation.sec_parser.revisions import PACKAGE, SHARED_PACKAGE, snapshot

    repository, harness = tmp_path / "repository", tmp_path / "harness/sec_parser"
    (repository / PACKAGE).mkdir(parents=True)
    (repository / PACKAGE / "run.py").write_text("old scorer")
    monkeypatch.chdir(repository)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "add", "src"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.test",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "before shared code",
        ],
        check=True,
    )
    harness.mkdir(parents=True)
    (harness / "run.py").write_text("current scorer")
    (harness.parent / "common").mkdir()
    (harness.parent / "common/output.py").write_text("shared writes")

    with snapshot(commit("HEAD"), harness) as archived:
        assert (archived / PACKAGE / "run.py").read_text() == "current scorer"
        assert (archived / SHARED_PACKAGE / "output.py").read_text() == "shared writes"


def test_live_base_is_where_the_branch_left_origin_main_and_needs_a_fetched_remote(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import subprocess
    from evaluation.sec_parser.git_targets import live_base

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Parser test")
    git("config", "user.email", "parser@example.test")
    git("config", "core.hooksPath", "/dev/null")
    git("commit", "-q", "--allow-empty", "-m", "fork point")
    fork = git("rev-parse", "HEAD")
    with pytest.raises(ValueError, match="git fetch origin"):
        live_base()
    git("checkout", "-qb", "feature")
    git("commit", "-q", "--allow-empty", "-m", "parser change")
    git("checkout", "-q", "main")
    git("commit", "-q", "--allow-empty", "-m", "landed after the branch")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "feature")

    assert live_base() == fork


def test_improved_training_cannot_hide_missing_passages_or_extra_flagged_holdout_filings():

    counts = {
        "filings": 90,
        "with_findings": 24,
        "exact_outlines": 66,
        "outline_labelled": 90,
        "placed_probes": 82,
        "expected_probes": 88,
    }
    base = {"training": counts, "test": counts}
    for change in ({"with_findings": 25}, {"placed_probes": 81}):
        verdict, _ = scorecard(base, {"training": counts, "test": counts | change})
        assert verdict.regression
    fewer_flagged = {"training": counts, "test": counts | {"with_findings": 23}}
    verdict, _ = scorecard(base, fewer_flagged)
    assert not verdict.regression
    with pytest.raises(ValueError, match="denominators"):
        scorecard(base, {"training": counts, "test": counts | {"expected_probes": 85}})


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_stacked_comparison_uses_committed_worker_and_reuses_both_postgres_runs(
    tmp_path, isolated_git_repositories, monkeypatch, get_session, capsys
):
    import subprocess
    from sqlalchemy import select
    from evaluation.sec_parser.comparison import compare_commits
    from evaluation.sec_parser.revisions import PACKAGE
    from database.documents.parser_evaluations import (
        ParserEvaluationComparison,
        ParserEvaluationRun,
    )

    monkeypatch.chdir(tmp_path)

    def git(*args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Parser test")
    git("config", "user.email", "parser@example.test")
    git("config", "core.hooksPath", "/dev/null")
    directory = tmp_path / PACKAGE
    directory.mkdir(parents=True)
    worker = directory / "snapshot_worker.py"
    worker.write_text("""import json, sys
from pathlib import Path
operation, revision, cache, output = sys.argv[1:5]
n = int((Path(__file__).parents[2] / 'outline-count').read_text())
if operation == 'identity':
    result = {'revision':revision, 'dirty': False, 'scorer_version':1,
              'corpora': {'training':'train','test':'test'}, 'tiktoken_version':'fixture'}
else:
    counts = {'filings':90, 'exact_outlines':n, 'outline_labelled':90,
              'with_findings':90-n, 'placed_probes':82, 'expected_probes':88, 'execution_errors':0}
    result = {'corpus_sha256': operation, 'parser_sha256': 'fixture', 'scorer_version': 1,
              'tiktoken_version': 'fixture', 'policy': {}, 'summary': {'all': counts}}
Path(output).write_text(json.dumps(result))
""")
    # The parser input lives outside the frozen scorer package.
    for branch, n in (("main", 60), ("parent", 66), ("top", 65)):
        if branch != "main":
            git("checkout", "-qb", branch)
        (tmp_path / "src/outline-count").write_text(str(n))
        git("add", "src")
        git("commit", "-qm", branch)
    worker.write_text("raise RuntimeError('dirty caller must not run')")

    def exercise(db):
        assert compare_commits(db, "top", "parent", 1).regression
        assert compare_commits(db, "top", "parent", 1).regression
        runs = db.scalars(select(ParserEvaluationRun)).all()
        links = db.scalars(select(ParserEvaluationComparison)).all()
        assert len(runs) == 2 and all(r.status == "completed" for r in runs)
        assert len(links) == 2 and links[0].baseline_id == links[1].baseline_id
        assert links[0].candidate_id != links[0].baseline_id

    await get_session.run_sync(exercise)
    printed = capsys.readouterr().out
    assert "66/90 -> 65/90" in printed and printed.count("Reusing") == 2
    assert worker.read_text().startswith("raise RuntimeError")

    git("branch", "-f", "parent", "main")
    verdict = await get_session.run_sync(
        lambda db: compare_commits(db, "top", "parent", 1)
    )
    assert not verdict.regression
    assert "60/90 -> 65/90" in capsys.readouterr().out


def test_published_pr_retains_the_target_branch_name_and_exact_base_sha(
    tmp_path, isolated_git_repositories, monkeypatch
):
    import json
    import subprocess
    from evaluation.sec_parser.comparison import (
        target_branch,
    )

    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    gh = tmp_path / "gh"
    response = json.dumps(
        {"state": "OPEN", "baseRefName": "middle", "baseRefOid": "b" * 40}
    )
    gh.write_text(f"#!/bin/sh\necho '{response}'\n")
    gh.chmod(0o755)
    import os

    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    assert target_branch("top") == ("middle", "b" * 40)
    subprocess.run(["git", "config", "branch.top.gh-merge-base", "main"], check=True)
    with pytest.raises(ValueError, match="disagrees"):
        target_branch("top")
