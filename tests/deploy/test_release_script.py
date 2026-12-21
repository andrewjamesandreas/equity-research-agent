"""release.sh pauses, deploys, verifies and resumes, or rolls back to the last release."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

RELEASE_SCRIPT = Path(__file__).parents[2] / "deploy" / "release.sh"

# Each stub records its arguments. `just production-check` fails while HEAD is
# at a tag listed in $FAILING_TAGS; the drain wait fails when $DRAIN_FAILS=1.
# `compose up` also records the tag being started.
STUBS = {
    "docker": """#!/usr/bin/env bash
if [[ " $* " == *" up "* ]]; then
    echo "compose-up $(git -C "$RELEASE_REPO" tag --points-at HEAD) $*" >>"$CALLS"
    exit 0
fi
echo "docker $*" >>"$CALLS"
if [[ "$*" == *wait-for-idle-research* && ${DRAIN_FAILS:-0} == 1 ]]; then exit 1; fi
""",
    "just": """#!/usr/bin/env bash
recipe=$5
echo "just $recipe $(git -C "$RELEASE_REPO" tag --points-at HEAD)" >>"$CALLS"
if [[ $recipe == production-check ]]; then
    for tag in $(git -C "$RELEASE_REPO" tag --points-at HEAD); do
        [[ " ${FAILING_TAGS:-} " == *" $tag "* ]] && exit 1
    done
fi
exit 0
""",
    "curl": """#!/usr/bin/env bash
echo "curl ${*: -1}" >>"$CALLS"
""",
}


@pytest.fixture
def release_host(tmp_path, tool_bin):
    """A tagged checkout, stubbed tools and a config, as on the VPS."""
    repo = tmp_path / "checkout"
    (repo / "deploy").mkdir(parents=True)
    shutil.copy(RELEASE_SCRIPT, repo / "deploy" / "release.sh")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)

    git("init", "-q")
    for tag in ("v1.0.0", "v1.1.0"):
        (repo / "compose.production.yml").write_text(f"# {tag}\n")
        git("add", ".")
        git("commit", "-qm", tag)
        git("tag", tag)

    for name, body in STUBS.items():
        stub = tool_bin / name
        stub.write_text(body)
        stub.chmod(0o755)
    config = tmp_path / "production.conf"
    config.write_text('BROWSER_ORIGIN="https://desk.example.test"\n')
    state = tmp_path / "released-tag"
    calls = tmp_path / "calls.log"
    calls.touch()

    def release(tag: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(repo / "deploy" / "release.sh"), tag],
            capture_output=True,
            text=True,
            env={
                **env,
                "PATH": f"{tool_bin}:{os.environ['PATH']}",
                "CALLS": str(calls),
                "RELEASE_REPO": str(repo),
                "RESEARCH_PILOT_CONFIG": str(config),
                "RESEARCH_PILOT_STATE": str(state),
                "RESEARCH_PILOT_LOCK": str(tmp_path / "release.lock"),
                **extra,
            },
        )

    def head_tag() -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "tag", "--points-at", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    return git, release, state, calls, head_tag, tmp_path


def test_release_pauses_drains_deploys_checks_and_resumes(release_host):
    _, release, state, calls, _, _ = release_host

    result = release("v1.1.0")

    assert result.returncode == 0, result.stdout + result.stderr
    assert state.read_text() == "v1.1.0\n"
    steps = [line.split()[0:2] for line in calls.read_text().splitlines()]
    log = calls.read_text()
    assert "pause-research-submissions" in log and "Release v1.1.0" in log
    assert steps == [
        ["docker", "compose"],
        ["docker", "compose"],
        ["just", "production-build"],
        ["just", "production-up"],
        ["just", "production-check"],
        ["curl", "https://desk.example.test/openapi.json"],
        ["docker", "compose"],
    ]
    assert log.splitlines()[-1].endswith(
        "resume-research-submissions --operator release.sh"
    )


def test_failed_release_restarts_previous_application_without_migrating_and_resumes(
    release_host,
):
    git, release, state, calls, head_tag, _ = release_host
    state.write_text("v1.0.0\n")
    git("checkout", "-q", "v1.1.0")

    result = release("v1.1.0", FAILING_TAGS="v1.1.0")

    assert result.returncode != 0
    assert head_tag() == "v1.0.0"
    assert state.read_text() == "v1.0.0\n"
    log = calls.read_text()
    assert "just production-up v1.0.0" not in log
    assert "compose-up v1.0.0 " in log and "--no-deps api worker web" in log
    assert "just production-check v1.0.0" in log
    assert log.splitlines()[-1].endswith(
        "resume-research-submissions --operator release.sh"
    )


def test_redeploying_an_older_release_keeps_the_schema(release_host):
    git, release, state, calls, _, _ = release_host
    state.write_text("v1.1.0\n")
    git("checkout", "-q", "v1.0.0")

    result = release("v1.0.0")

    assert result.returncode == 0, result.stdout + result.stderr
    assert state.read_text() == "v1.0.0\n"
    log = calls.read_text()
    assert "just production-up" not in log
    assert "compose-up v1.0.0 " in log


def test_failed_rollback_leaves_research_paused(release_host):
    git, release, state, calls, head_tag, _ = release_host
    state.write_text("v1.0.0\n")
    git("checkout", "-q", "v1.1.0")

    result = release("v1.1.0", FAILING_TAGS="v1.1.0 v1.0.0")

    assert result.returncode != 0
    assert "ROLLBACK FAILED" in result.stdout
    assert "resume-research-submissions" not in calls.read_text()


def test_drain_timeout_restores_previous_checkout_without_building_and_resumes(
    release_host,
):
    git, release, state, calls, head_tag, _ = release_host
    state.write_text("v1.0.0\n")
    git("checkout", "-q", "v1.1.0")

    result = release("v1.1.0", DRAIN_FAILS="1")

    assert result.returncode != 0
    assert head_tag() == "v1.0.0"
    assert state.read_text() == "v1.0.0\n"
    log = calls.read_text()
    assert "just" not in log
    assert log.splitlines()[-1].endswith(
        "resume-research-submissions --operator release.sh"
    )


@pytest.mark.parametrize("tag", ["v1.0.0", "v1.1.0; rm -rf /"])
def test_release_refuses_a_tag_other_than_the_checked_out_version(release_host, tag):
    _, release, _, calls, _, _ = release_host

    result = release(tag)

    assert result.returncode != 0
    assert calls.read_text() == ""


def test_release_refuses_to_start_while_another_release_holds_the_lock(
    release_host, hold_lock
):
    _, release, _, calls, _, tmp_path = release_host

    with hold_lock(tmp_path / "release.lock"):
        result = release("v1.1.0")

    assert result.returncode == 75
    assert calls.read_text() == ""
