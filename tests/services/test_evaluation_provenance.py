"""Check the run labels every evaluation records about its code and packages."""

import subprocess
from importlib.metadata import version

import pytest

from evaluation.common import provenance


def test_git_revision_prefers_the_deployed_commit_and_tolerates_a_missing_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_COMMIT_SHA", "deployed")
    assert provenance.git_revision() == "deployed"

    monkeypatch.delenv("GIT_COMMIT_SHA")
    assert provenance.git_revision() == provenance.checkout_revision()

    def no_checkout(*args, **kwargs):
        raise subprocess.CalledProcessError(128, args[0])

    monkeypatch.setattr(provenance.subprocess, "run", no_checkout)
    assert provenance.git_revision() is None


@pytest.mark.parametrize(
    ("saved", "message"),
    [
        ({"pydantic": version("pydantic")}, "requires saved runtime dependency"),
        (
            {**provenance.runtime_packages(), "not-installed-package": "1.0"},
            "dependency not-installed-package is unavailable",
        ),
        (
            {**provenance.runtime_packages(), "pydantic": "retired-version"},
            "dependency pydantic differs from saved version",
        ),
    ],
)
def test_saved_runtime_packages_must_be_complete_installed_and_identical(
    saved: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=f"Rerun {message}"):
        provenance.require_runtime_packages(saved, operation="Rerun")


def test_saved_runtime_packages_matching_the_installation_pass() -> None:
    provenance.require_runtime_packages(
        provenance.runtime_packages(), operation="Replay"
    )
