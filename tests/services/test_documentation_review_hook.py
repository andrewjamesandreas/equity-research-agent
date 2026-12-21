"""Exercise documentation routing and review decisions in disposable Git repos."""

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


HOOK_PATH = (
    Path(__file__).resolve().parents[2] / ".agents/hooks/documentation_review.sh"
)
QUESTION_SOURCE = "src/app/services/research_jobs/question_assessment/agent.py"
QUESTION_GUIDES = (
    "src/app/services/research_jobs/question_assessment/README.md",
    "docs/investment-agents.md",
)


# The hook's case table owns the full path-to-guide mapping. These routes cover
# a nested area that must win over its parent and a root-level runtime file.
ROUTES = (
    (
        "src/app/services/research_jobs/sec_evidence/configurations/champion.yaml",
        (
            "src/app/services/research_jobs/sec_evidence/configurations/README.md",
            "src/app/services/research_jobs/sec_evidence/README.md",
            "docs/data-engineering-pipelines.md",
        ),
    ),
    ("src/app/config/settings.py", ("docs/runtime-configuration.md",)),
)


def isolated_git_environment() -> dict[str, str]:
    """Keep subprocesses independent of inherited Git paths and configuration."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return environment


def set_hook_locale(locale_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Select an available locale for the actual shell sorting regression."""
    if locale_name != "C":
        if shutil.which("locale") is None:
            pytest.skip("Locale regression coverage requires the locale executable")
        available_locales = subprocess.run(
            ["locale", "-a"],
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout.splitlines()
        normalized_locale = locale_name.lower().replace("-", "")
        available_locale = next(
            (
                name
                for name in available_locales
                if name.lower().replace("-", "") == normalized_locale
            ),
            None,
        )
        if available_locale is None:
            pytest.skip(f"Locale regression coverage requires {locale_name}")
        locale_name = available_locale
    monkeypatch.setenv("LC_ALL", locale_name)


def run_git(repo: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run Git without inherited repository selection or personal configuration."""
    return subprocess.run(
        ["git", *arguments],
        cwd=repo,
        env=isolated_git_environment(),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )


def write_file(repo: Path, relative_path: str, text: str) -> None:
    """Write a fixture file inside the disposable repository."""
    destination = repo / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text)


def run_hook(
    repo: Path, *arguments: str, event: Mapping[str, object] | None = None
) -> subprocess.CompletedProcess[str]:
    """Invoke the copied hook through its Bash command and JSON event interface."""
    return subprocess.run(
        ["bash", str(repo / "documentation_review.sh"), *arguments],
        cwd=repo,
        env=isolated_git_environment(),
        input=json.dumps(event or {}),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )


@pytest.fixture(scope="module")
def hook_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Commit a pristine baseline once; each test receives its own full copy."""
    for executable in ("bash", "git", "jq"):
        if shutil.which(executable) is None:
            pytest.skip(f"Documentation hook tests require {executable}")
    template = tmp_path_factory.mktemp("documentation-hook-template")
    run_git(template, "init")
    run_git(template, "config", "user.name", "Hook test")
    run_git(template, "config", "user.email", "hook-test@example.com")
    shutil.copyfile(HOOK_PATH, template / "documentation_review.sh")
    write_file(template, ".gitignore", ".doc-review-state/\n*.ignored\n")
    for source, guides in ((QUESTION_SOURCE, QUESTION_GUIDES), *ROUTES):
        write_file(template, source, "before\n")
        for guide in guides:
            write_file(template, guide, "# Owning guide\n")
    run_git(template, "add", ".")
    run_git(template, "commit", "-m", "Fixture baseline")
    return template


@pytest.fixture
def hook_repo(
    hook_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Isolate Git index, worktree, and review state without rebuilding history."""
    monkeypatch.setenv("LC_ALL", "C")
    shutil.copytree(hook_template, tmp_path, dirs_exist_ok=True)
    return tmp_path


@pytest.mark.parametrize(
    ("source", "guides"), ROUTES, ids=["nested-configuration", "runtime-configuration"]
)
def test_changed_source_routes_to_owning_guides(
    hook_repo: Path, source: str, guides: tuple[str, ...]
) -> None:
    write_file(hook_repo, source, "after\n")

    assert json.loads(run_hook(hook_repo, "--affected-docs").stdout) == sorted(guides)


@pytest.mark.parametrize("change_kind", ["unstaged", "staged", "untracked"])
def test_changed_sources_are_discovered(hook_repo: Path, change_kind: str) -> None:
    source = QUESTION_SOURCE
    if change_kind == "untracked":
        source = "src/app/services/research_jobs/question_assessment/new_agent.py"
    write_file(hook_repo, source, "after\n")
    if change_kind == "staged":
        run_git(hook_repo, "add", source)

    assert json.loads(run_hook(hook_repo, "--affected-docs").stdout) == sorted(
        QUESTION_GUIDES
    )


def test_ignored_untracked_sources_do_not_require_review(hook_repo: Path) -> None:
    write_file(
        hook_repo,
        "src/app/services/research_jobs/question_assessment/local.ignored",
        "ignored\n",
    )

    assert json.loads(run_hook(hook_repo, "--affected-docs").stdout) == []
    assert run_hook(hook_repo, event={"hook_event_name": "Stop"}).stdout == ""


def test_test_only_change_does_not_require_review(hook_repo: Path) -> None:
    write_file(hook_repo, "tests/services/test_assessment.py", "# New test\n")

    assert json.loads(run_hook(hook_repo, "--affected-docs").stdout) == []
    assert run_hook(hook_repo, event={"hook_event_name": "Stop"}).stdout == ""


@pytest.mark.parametrize("locale_name", ["C", "en_GB.UTF-8"])
def test_shared_candidates_and_review_groups_are_deduplicated(
    hook_repo: Path, locale_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # All routes run under C; this mixed-route case retains locale-sensitive sorting.
    set_hook_locale(locale_name, monkeypatch)
    extraction_source = "src/evaluation/sec_extraction/new_run.py"
    guides = (
        "docs/investment-agents.md",
        "src/app/services/research_jobs/question_assessment/README.md",
        "src/evaluation/README.md",
        "src/evaluation/sec_extraction/README.md",
    )
    write_file(hook_repo, QUESTION_SOURCE, "after\n")
    write_file(
        hook_repo,
        "src/app/services/research_jobs/question_assessment/new_agent.py",
        "new\n",
    )
    write_file(hook_repo, extraction_source, "new\n")

    assert json.loads(run_hook(hook_repo, "--affected-docs").stdout) == sorted(guides)
    decision = json.loads(run_hook(hook_repo, event={"hook_event_name": "Stop"}).stdout)
    assert decision["decision"] == "block"
    assert decision["reason"].count(QUESTION_GUIDES[0]) == 1


@pytest.mark.parametrize("completion", ["command", "stop-event"])
def test_explicit_no_change_review_allows_completion(
    hook_repo: Path, completion: str
) -> None:
    write_file(hook_repo, QUESTION_SOURCE, "after\n")
    stop_event = {"session_id": "review-session", "hook_event_name": "Stop"}

    decision = json.loads(run_hook(hook_repo, event=stop_event).stdout)
    assert decision["decision"] == "block"
    assert "Documentation review required" in decision["reason"]
    for guide in QUESTION_GUIDES:
        assert guide in decision["reason"]

    requested = run_hook(
        hook_repo,
        event={
            "session_id": "review-session",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "$doc-review",
        },
    )
    assert requested.stdout == ""
    if completion == "command":
        completed = run_hook(hook_repo, "--complete-review")
    else:
        completed = run_hook(hook_repo, event=stop_event)
    assert completed.stdout == ""
    assert run_hook(hook_repo, event=stop_event).stdout == ""
    assert run_git(hook_repo, "diff", "--name-only").stdout.splitlines() == [
        QUESTION_SOURCE
    ]


def test_manual_review_completion_does_not_wait_for_an_open_input_stream(
    hook_repo: Path,
) -> None:
    write_file(hook_repo, QUESTION_SOURCE, "after\n")
    stop_event = {"session_id": "review-session", "hook_event_name": "Stop"}
    assert (
        json.loads(run_hook(hook_repo, event=stop_event).stdout)["decision"] == "block"
    )
    read_end, write_end = os.pipe()

    try:
        subprocess.run(
            ["bash", str(hook_repo / "documentation_review.sh"), "--complete-review"],
            cwd=hook_repo,
            env=isolated_git_environment(),
            stdin=read_end,
            capture_output=True,
            check=True,
            timeout=10,
        )
    finally:
        os.close(read_end)
        os.close(write_end)

    assert run_hook(hook_repo, event=stop_event).stdout == ""


@pytest.mark.parametrize("change", ["new-path", "different-session"])
def test_completed_review_only_covers_matching_paths_and_session(
    hook_repo: Path, change: str
) -> None:
    write_file(hook_repo, QUESTION_SOURCE, "after\n")
    stop_event = {"session_id": "review-session", "hook_event_name": "Stop"}
    assert (
        json.loads(run_hook(hook_repo, event=stop_event).stdout)["decision"] == "block"
    )
    run_hook(hook_repo, "--complete-review")
    assert run_hook(hook_repo, event=stop_event).stdout == ""

    if change == "new-path":
        write_file(
            hook_repo,
            "src/app/services/research_jobs/question_assessment/new_agent.py",
            "new\n",
        )
    else:
        stop_event["session_id"] = "another-session"

    assert (
        json.loads(run_hook(hook_repo, event=stop_event).stdout)["decision"] == "block"
    )


def test_changing_one_owning_guide_satisfies_the_group(hook_repo: Path) -> None:
    write_file(hook_repo, QUESTION_SOURCE, "after\n")
    write_file(hook_repo, QUESTION_GUIDES[1], "# Updated owning guide\n")

    assert run_hook(hook_repo, event={"hook_event_name": "Stop"}).stdout == ""


def test_newly_mapped_source_requires_review_before_staging(hook_repo: Path) -> None:
    write_file(hook_repo, QUESTION_SOURCE, "after\n")
    event = {
        "session_id": "review-session",
        "hook_event_name": "PreToolUse",
        "tool_input": {"command": "git add ."},
    }

    decision = json.loads(run_hook(hook_repo, event=event).stdout)
    assert decision["decision"] == "block"
    assert QUESTION_GUIDES[0] in decision["reason"]
    run_hook(hook_repo, "--complete-review")
    assert run_hook(hook_repo, event=event).stdout == ""
