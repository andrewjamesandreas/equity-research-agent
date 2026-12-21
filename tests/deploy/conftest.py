"""Shared tools for exercising the release shell scripts."""

import fcntl
import shutil
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest

# macOS lacks util-linux flock. This stand-in supports only `flock -n FD`, as the
# release scripts call it, through the same flock(2) lock.
FLOCK_STUB = """#!/usr/bin/env python3
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[2]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
"""


@pytest.fixture
def tool_bin(tmp_path: Path) -> Path:
    """A directory to prepend to PATH, providing flock where the host lacks it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if shutil.which("flock") is None:
        stub = bin_dir / "flock"
        stub.write_text(FLOCK_STUB)
        stub.chmod(0o755)
    return bin_dir


@pytest.fixture
def hold_lock() -> Callable[[Path], AbstractContextManager[None]]:
    """Hold an exclusive flock on a file, as a concurrent release would."""

    @contextmanager
    def hold(path: Path) -> Iterator[None]:
        with path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    return hold
