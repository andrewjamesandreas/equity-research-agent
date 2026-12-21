"""Identify the code, packages and files an evaluation measured.

`git_revision` labels a run that may execute from a deployed image. Use
`checkout_revision` where the label must be the local checkout's commit, such as
a run identity compared with that checkout's working-tree state.
"""

import json
import os
import subprocess
from collections.abc import Iterable, Mapping
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

# The model-call stack whose versions decide extraction outputs and costs.
# Saved snapshots keep this order.
MODEL_CALL_PACKAGES = ("pydantic-ai-slim", "genai-prices", "openai", "pydantic")

_SOURCE_DIRECTORY = Path(__file__).resolve().parent


def checkout_revision() -> str:
    """Return the commit checked out where this evaluation source lives.

    Raises:
        subprocess.CalledProcessError: The source is not in a Git checkout.
        FileNotFoundError: Git is not installed.
    """
    return subprocess.run(
        ["git", "-C", str(_SOURCE_DIRECTORY), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def git_revision() -> str | None:
    """Return `GIT_COMMIT_SHA`, else the checkout's commit, else None."""
    if revision := os.environ.get("GIT_COMMIT_SHA"):
        return revision
    try:
        return checkout_revision() or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def runtime_packages(names: Iterable[str] = MODEL_CALL_PACKAGES) -> dict[str, str]:
    """Return the installed version of each named distribution, in order."""
    return {name: version(name) for name in names}


def require_runtime_packages(
    saved: object, *, operation: str, required: Iterable[str] = MODEL_CALL_PACKAGES
) -> None:
    """Check that every saved package version is the one installed now.

    Args:
        saved: The saved mapping of distribution name to version.
        operation: Name of the check's caller, used in error messages.
        required: Distributions the saved mapping must include.

    Raises:
        ValueError: A required version was not saved, a saved package is not
            installed, or an installed version differs from the saved one.
    """
    if not isinstance(saved, Mapping) or not set(required).issubset(saved):
        raise ValueError(f"{operation} requires saved runtime dependency versions")
    for name, saved_version in saved.items():
        try:
            installed = version(name)
        except PackageNotFoundError as exc:
            raise ValueError(f"{operation} dependency {name} is unavailable") from exc
        if installed != saved_version:
            raise ValueError(
                f"{operation} dependency {name} differs from saved version"
            )


def file_sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file's bytes."""
    return sha256(path.read_bytes()).hexdigest()


def spaced_ascii_json_digest(identity: Mapping[str, object]) -> str:
    """Return the SHA-256 hex digest of a run identity in its saved encoding.

    This is ``json.dumps(identity, sort_keys=True)``. Its keys are sorted as in
    `app.domain.contract_types.canonical_json`, but it keeps Python's default
    ``", "`` and ``": "`` separators and escapes non-ASCII text as ``\\uXXXX``.
    Parser and retrieval runs are saved and reused under digests in this
    encoding, so switching them to the canonical encoding would orphan every
    saved run. New identities should use `canonical_content_digest` instead.
    """
    return sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
