"""Measure a committed parser revision with a chosen evaluation package.

The revision supplies the parser, chunker and policy; the installed package
supplies the scorer and labels, so both sides are scored the same way.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from evaluation.sec_parser.corpus import Cohort
from evaluation.sec_parser.report import CohortReport

PACKAGE = Path("src/evaluation/sec_parser")
# Shared evaluation code the parser evaluation imports, installed with it.
SHARED_PACKAGE = Path("src/evaluation/common")


@contextmanager
def snapshot(revision: str, harness: Path | None = None) -> Iterator[Path]:
    """Extract a revision's committed `src`, optionally installing `harness` in it."""
    with TemporaryDirectory(prefix="sec-parser-revision-") as directory:
        folder = Path(directory)
        archive = folder / "source.tar"
        subprocess.run(
            ["git", "archive", "--format=tar", f"--output={archive}", revision, "src"],
            check=True,
        )
        with tarfile.open(archive) as source:
            source.extractall(folder, filter="data")
        if harness is not None:
            install_harness(folder, harness)
        yield folder


def install_harness(folder: Path, harness: Path) -> None:
    """Replace a snapshot's parser evaluation package, and `common` beside it if present."""
    shared = harness.parent / SHARED_PACKAGE.name
    for source, destination in ((harness, PACKAGE), (shared, SHARED_PACKAGE)):
        if not source.is_dir():
            continue
        if (folder / destination).exists():
            shutil.rmtree(folder / destination)
        shutil.copytree(
            source, folder / destination, ignore=shutil.ignore_patterns("__pycache__")
        )


def identity(folder: Path, revision: str) -> dict:
    """Return the revision's run identity. Raises ValueError if the worker fails."""
    # Identity reads no filings, but older workers still take a cache argument.
    return _run_worker(folder, revision, "identity", Path(), 1)


def measure(
    folder: Path,
    revision: str,
    cohort: Cohort,
    workers: int,
    *,
    cache: Path | None = None,
    split: str | None = None,
) -> CohortReport:
    """Measure one cohort with an extracted revision's parser.

    Raises:
        ValueError: The worker failed or wrote an unreadable report.
    """
    result = _run_worker(
        folder, revision, cohort.name, cache or cohort.cache, workers, split=split
    )
    return CohortReport.model_validate(result)


def _run_worker(
    folder: Path,
    revision: str,
    operation: str,
    cache: Path,
    workers: int,
    *,
    split: str | None = None,
) -> dict:
    # Keep this command line: workers committed in older revisions still parse it.
    output = folder / f"{operation}.json"
    command = [
        sys.executable,
        "-P",
        str(folder / PACKAGE / "snapshot_worker.py"),
        operation,
        revision,
        str(cache.resolve()),
        str(output),
        "--workers",
        str(workers),
    ]
    if split:
        command.extend(["--split", split])
    process = subprocess.run(
        command,
        env={**os.environ, "PYTHONPATH": str(folder / "src")},
        text=True,
        capture_output=True,
    )
    if process.returncode:
        detail = process.stderr.strip().splitlines()
        raise ValueError(
            f"{revision[:12]} {operation}: {detail[-1] if detail else 'snapshot worker failed'}"
        )
    return json.loads(output.read_text())
