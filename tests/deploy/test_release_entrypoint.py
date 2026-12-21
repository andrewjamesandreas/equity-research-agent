"""The SSH entry point releases only a well-formed tag that main contains."""

import os
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).parents[2] / "deploy" / "release-entrypoint.sh"
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}
# Each tagged commit's release.sh records which version ran and its argument.
RECORDING_RELEASE = """#!/usr/bin/env bash
echo "{version} $*" >>"$RELEASES"
echo "release output from {version}"
"""


@pytest.fixture
def release_origin(tmp_path, tool_bin):
    """An origin with released tags, an unmerged tag, and a deployment clone."""
    env = {**os.environ, **GIT_IDENTITY}
    source = tmp_path / "source"

    def git(*args: str, cwd: Path = source) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            env=env,
            capture_output=True,
            text=True,
        ).stdout.strip()

    (source / "deploy").mkdir(parents=True)
    git("init", "-q", "-b", "main")
    for version in ("v1.0.0", "v1.1.0"):
        release = source / "deploy" / "release.sh"
        release.write_text(RECORDING_RELEASE.format(version=version))
        release.chmod(0o755)
        git("add", ".")
        git("commit", "-qm", version)
        git("tag", version)
    git("checkout", "-qb", "unreviewed")
    (source / "deploy" / "release.sh").write_text(
        RECORDING_RELEASE.format(version="v9.9.9")
    )
    git("commit", "-qam", "unreviewed")
    git("tag", "v9.9.9")
    git("checkout", "-q", "main")

    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(source), str(origin)], check=True
    )
    checkout = tmp_path / "checkout"
    subprocess.run(
        ["git", "clone", "-q", "--no-tags", str(origin), str(checkout)],
        check=True,
        env=env,
    )

    releases = tmp_path / "releases.log"
    releases.touch()

    def invoke(ssh_command: str | None) -> subprocess.CompletedProcess[str]:
        run_env = {
            **env,
            "PATH": f"{tool_bin}:{os.environ['PATH']}",
            "RESEARCH_PILOT_REPO": str(checkout),
            "RESEARCH_PILOT_LOCK": str(tmp_path / "release.lock"),
            "RESEARCH_PILOT_LOG_DIR": str(tmp_path / "logs"),
            "RELEASES": str(releases),
        }
        if ssh_command is not None:
            run_env["SSH_ORIGINAL_COMMAND"] = ssh_command
        return subprocess.run(
            ["bash", str(ENTRYPOINT)], capture_output=True, text=True, env=run_env
        )

    def local_tags() -> list[str]:
        return git("tag", cwd=checkout).split()

    return invoke, releases, local_tags, tmp_path


def test_entrypoint_checks_out_and_runs_that_tags_own_release(release_origin):
    invoke, releases, local_tags, tmp_path = release_origin

    result = invoke("v1.0.0")

    assert result.returncode == 0, result.stderr
    assert releases.read_text() == "v1.0.0 v1.0.0\n"
    assert local_tags() == ["v1.0.0"]
    assert "release output from v1.0.0" in result.stdout
    (log,) = (tmp_path / "logs").iterdir()
    assert log.read_text() == "release output from v1.0.0\n"


def test_entrypoint_refuses_anything_but_a_version_tag_without_side_effects(
    release_origin,
):
    invoke, releases, local_tags, _ = release_origin
    # Each refusal leaves the origin untouched, so one origin serves every input.
    commands = (
        None,
        "",
        "bash",
        "v1.0.0; touch /tmp/pwned",
        "v1.0.0 --force",
        "1.0.0",
        "v1.0",
    )

    returncodes = {command: invoke(command).returncode for command in commands}

    assert returncodes == dict.fromkeys(commands, 64)
    assert releases.read_text() == ""
    assert local_tags() == []


@pytest.mark.parametrize("tag", ["v2.0.0", "v9.9.9"], ids=["missing", "not-on-main"])
def test_entrypoint_refuses_a_tag_that_main_does_not_contain(release_origin, tag):
    invoke, releases, _, _ = release_origin

    result = invoke(tag)

    assert result.returncode != 0
    assert releases.read_text() == ""


def test_entrypoint_refuses_to_start_while_another_release_holds_the_lock(
    release_origin, hold_lock
):
    invoke, releases, _, tmp_path = release_origin

    with hold_lock(tmp_path / "release.lock"):
        result = invoke("v1.1.0")

    assert result.returncode == 75
    assert releases.read_text() == ""
