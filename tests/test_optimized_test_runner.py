"""Exercise the runner's process boundary with a tiny stand-in pytest module."""

import asyncio
import json
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

import pytest

from run_optimized_test_groups import (
    run_full_suite,
    run_groups,
    run_process,
)


@pytest.fixture
def pytest_project(tmp_path: Path) -> Path:
    """Keep synthetic projects independent of ancestor pytest configuration."""
    # Exercise ancestor discovery even when the outer test uses external temp files.
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    project = tmp_path / "project"
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n")
    return project


@pytest.mark.asyncio
async def test_worker_counts_subtest_time_once_and_retains_its_failure(pytest_project):
    (pytest_project / "conftest.py").write_text("""
import pytest

@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    report.duration = 3.0 if report.when == "call" else 1.0
    return report
""")
    (pytest_project / "test_citations.py").write_text("""
def test_kinds(subtests):
    with subtests.test(kind="statement"):
        assert True
    with subtests.test(kind="quote"):
        assert False
""")
    output = pytest_project / "results"
    summary = await run_full_suite(root=pytest_project, output_dir=output, workers=1)

    nodeid = "test_citations.py::test_kinds"
    report = json.loads((output / "worker-1.json").read_text())
    testcase = ET.parse(output / "worker-1.xml").find(".//testcase")
    assert summary["success"] is False
    assert report["outcomes"] == {nodeid: "failed"}
    assert report["durations"] == {nodeid: 5.0}
    assert testcase is not None and float(testcase.attrib["time"]) == 5.0
    assert testcase.find("failure") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("markexpr", "expected_code", "expected_test"),
    [
        # The failing integration test proves "not integration" deselects it.
        ("not integration", 0, "tests/test_unit.py::test_unit"),
        ("integration", 1, "tests/test_integration.py::test_integration"),
    ],
)
async def test_cli_preserves_marker_selection_and_failure_with_configured_artifacts(
    pytest_project,
    monkeypatch,
    markexpr,
    expected_code,
    expected_test,
):
    scripts = pytest_project / "tests"
    scripts.mkdir()
    for name in ("run_optimized_test_groups.py", "parallel_test_worker.py"):
        shutil.copy2(Path(__file__).with_name(name), scripts / name)
    (pytest_project / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    integration: database integration\n"
    )
    (scripts / "test_unit.py").write_text("def test_unit():\n    assert True\n")
    (scripts / "test_integration.py").write_text(
        "import pytest\n\n@pytest.mark.integration\n"
        "def test_integration():\n    assert False\n"
    )
    output = pytest_project / "configured artifacts with spaces"
    monkeypatch.setenv("TEST_OUTPUT_DIR", str(output))
    cli_log = pytest_project / "cli.log"
    returncode = await asyncio.wait_for(
        run_process(
            root=pytest_project,
            log_path=cli_log,
            arguments=(
                str(scripts / "run_optimized_test_groups.py"),
                "--suite",
                "full",
                "--workers",
                "2",
                "-m",
                markexpr,
            ),
        ),
        timeout=30,
    )
    assert returncode == expected_code, cli_log.read_text()
    summary = json.loads((output / "summary.json").read_text())
    inventory = json.loads((output / "inventory.json").read_text())
    assert [case["nodeid"] for case in inventory["inventory"]] == [expected_test]
    assert summary["coverage"]["collected"] == summary["coverage"]["executed"] == 1
    assert summary["success"] is (expected_code == 0)


@pytest.mark.asyncio
async def test_full_suite_preserves_collection_and_reports_every_case_once(
    pytest_project,
):
    # The second module registers state that the first module requires at runtime.
    # Collecting only assigned modules would change normal pytest semantics.
    (pytest_project / "test_first.py").write_text("""
import builtins
import pytest

@pytest.mark.parametrize("value", [1, 2, 3])
def test_registered(value):
    assert builtins.full_suite_registration == "ready"
""")
    (pytest_project / "test_second.py").write_text("""
import builtins
builtins.full_suite_registration = "ready"

def test_other():
    assert True
""")
    output = pytest_project / "full suite artifacts"
    summary = await run_full_suite(root=pytest_project, output_dir=output, workers=2)
    assert summary["success"] is True
    assert summary["coverage"] == {
        "collected": 4,
        "executed": 4,
        "missing": [],
        "duplicates": [],
        "unexpected": [],
        "skipped": [],
        "failed": [],
    }
    reports = [
        json.loads(path.read_text()) for path in output.glob("worker-[0-9].json")
    ]
    assert sorted(len(report["selected"]) for report in reports) == [1, 3]
    assert all(len(report["inventory"]) == 4 for report in reports)
    assert len(list(output.glob("worker-*.xml"))) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "behavior", ["assert False", "pytest.skip('unexecuted')", "os._exit(0)"]
)
async def test_full_suite_rejects_failure_skip_and_successful_exit_without_coverage(
    pytest_project, behavior
):
    if behavior == "assert False":
        # A plugin may override pytest's exit code after it reports a failure.
        (pytest_project / "conftest.py").write_text(
            "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 0\n"
        )
    (pytest_project / "test_bad.py").write_text(
        f"import os\nimport pytest\n\ndef test_bad():\n    {behavior}\n"
    )
    (pytest_project / "test_good.py").write_text("def test_good():\n    assert True\n")
    output = pytest_project / "results"
    summary = await run_full_suite(root=pytest_project, output_dir=output, workers=2)
    assert summary["success"] is False
    outcomes = {
        nodeid
        for path in output.glob("worker-[0-9].json")
        for nodeid in json.loads(path.read_text())["outcomes"]
    }
    assert "test_good.py::test_good" in outcomes
    if behavior.startswith("os."):
        assert summary["coverage"]["missing"] == ["test_bad.py::test_bad"]
        assert all(group["returncode"] == 0 for group in summary["groups"])
    elif behavior.startswith("pytest."):
        assert summary["coverage"]["skipped"] == ["test_bad.py::test_bad"]
    else:
        assert summary["coverage"]["failed"] == ["test_bad.py::test_bad"]
        assert all(group["returncode"] == 0 for group in summary["groups"])


@pytest.mark.asyncio
async def test_groups_overlap_with_bounded_workers_and_keep_failure_evidence(tmp_path):
    # File locking observes real overlap across interpreters, rather than
    # replacing subprocess scheduling with a mocked concurrency counter.
    (tmp_path / "pytest.py").write_text("""
import fcntl
import json
from pathlib import Path
import sys
import time

name = sys.argv[2]
state_path = Path("state.json")
def record(delta):
    with Path("state.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_path.read_text()) if state_path.exists() else {"active": 0, "max": 0}
        state["active"] += delta
        state["max"] = max(state["max"], state["active"])
        state_path.write_text(json.dumps(state))
        return state
record(1)
Path(name + ".args").write_text(json.dumps(sys.argv[1:]))
deadline = time.monotonic() + 5
while record(0)["max"] < 2:
    if time.monotonic() > deadline:
        raise RuntimeError("Groups never overlapped")
    time.sleep(0.01)
record(-1)
for arg in sys.argv:
    if arg.startswith("--junitxml="):
        Path(arg.split("=", 1)[1]).write_text("<testsuite tests='1'/>")
print(name + " stdout")
print(name + " stderr", file=sys.stderr)
raise SystemExit(1 if name == "failure" else 0)
""")
    output = tmp_path / "artifacts with spaces"
    results = await run_groups(
        root=tmp_path,
        output_dir=output,
        workers=2,
        groups=(("first", "first"), ("failure", "failure"), ("last", "last")),
    )
    assert [result.returncode for result in results] == [0, 1, 0]
    assert json.loads((tmp_path / "state.json").read_text()) == {
        "active": 0,
        "max": 2,
    }
    for name in ("first", "failure", "last"):
        assert set((output / f"{name}.log").read_text().splitlines()) == {
            f"{name} stderr",
            f"{name} stdout",
        }
        assert (output / f"{name}.xml").exists()
        args = json.loads((tmp_path / f"{name}.args").read_text())
        assert f"cache_dir={output / (name + '-cache')}" in args


@pytest.mark.asyncio
async def test_cancellation_reaps_running_child_and_does_not_start_queued_group(
    tmp_path,
):
    (tmp_path / "pytest.py").write_text("""
from pathlib import Path
import signal
import sys

def stop(*args):
    Path("interrupted").touch()
    raise SystemExit(0)

signal.signal(signal.SIGINT, stop)
Path(sys.argv[2] + ".started").touch()
signal.pause()
""")
    task = asyncio.create_task(
        run_groups(
            root=tmp_path,
            output_dir=tmp_path / "output",
            workers=1,
            groups=(("running", "running"), ("queued", "queued")),
        )
    )
    try:
        async with asyncio.timeout(5):
            while not (tmp_path / "running.started").exists():
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (tmp_path / "interrupted").exists()
    assert not (tmp_path / "queued.started").exists()
