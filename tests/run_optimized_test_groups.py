"""Run isolated pytest processes without installing extra plugins.

Full suite: uv run python tests/run_optimized_test_groups.py --suite full --workers 4
Original four modules: uv run python tests/run_optimized_test_groups.py --workers 4
Use --timings previous/worker-1.xml from a one-worker run to balance modules.
Use -m 'not integration' or -m integration to run a marked subset.
TEST_OUTPUT_DIR sets the artifact directory unless --output-dir overrides it.
CI runs the full suite with two workers on one host.

Requires the same Docker/dependency setup as pytest. Each group keeps its own
log, JUnit report and cache in the printed output directory. Just recipes and
CI use this runner; direct pytest remains available for serial or focused runs.
"""

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from time import perf_counter
import xml.etree.ElementTree as ET


TEST_GROUPS = (
    ("pipeline", "tests/services/test_financial_memo_pipeline.py"),
    ("api", "tests/services/test_financial_memo_api.py"),
    ("review", "tests/services/test_sec_extraction_review.py"),
    ("quality", "tests/services/test_sec_extraction_quality.py"),
)


@dataclass(frozen=True)
class GroupResult:
    group: str
    seconds: float
    returncode: int


async def run_process(*, root: Path, log_path: Path, arguments: tuple[str, ...]) -> int:
    """Own one subprocess and reap its process group when cancelled."""
    with log_path.open("w") as log:
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                *arguments,
                cwd=root,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        )
        process = None
        try:
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                # Cancellation can arrive after fork but before create_subprocess
                # returns. Retain ownership so that child is still reaped.
                process = await spawn
                raise
            return await process.wait()
        finally:
            if process is not None and process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except TimeoutError:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await process.wait()


async def run_groups(
    *,
    root: Path,
    output_dir: Path,
    workers: int,
    groups: tuple[tuple[str, str], ...] = TEST_GROUPS,
) -> tuple[GroupResult, ...]:
    """Run pytest groups with bounded concurrency; cancel and reap on failure.

    Test failures are collected across all groups. Cancelling this coroutine
    interrupts running children and prevents queued groups from starting.
    The caller owns a new output directory; existing directories are rejected
    so concurrent invocations cannot overwrite each other's evidence.
    """
    if workers < 1:
        raise ValueError("workers must be positive")
    output_dir.mkdir(parents=True, exist_ok=False)
    limit = asyncio.Semaphore(workers)

    async def run_group(name: str, module: str) -> GroupResult:
        async with limit:
            started = perf_counter()
            returncode = await run_process(
                root=root,
                log_path=output_dir / f"{name}.log",
                arguments=(
                    "-m",
                    "pytest",
                    "-q",
                    module,
                    "--durations=0",
                    "-o",
                    f"cache_dir={output_dir / (name + '-cache')}",
                    f"--junitxml={output_dir / (name + '.xml')}",
                ),
            )
            return GroupResult(name, perf_counter() - started, returncode)

    tasks = [asyncio.create_task(run_group(*group)) for group in groups]
    try:
        return tuple(await asyncio.gather(*(asyncio.shield(task) for task in tasks)))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_full_suite(
    *,
    root: Path,
    output_dir: Path,
    workers: int,
    timings: Path | None = None,
    markexpr: str | None = None,
) -> dict:
    """Run every collected case once, keeping modules and their fixtures together.

    Each worker owns its session fixtures, including its PostgreSQL container.
    Without prior JUnit timings, database fixture costs provide initial weights.
    Inventory, assignments, outcomes and coverage checks remain in output_dir.
    """
    if workers not in (1, 2, 4):
        raise ValueError("workers must be 1, 2 or 4")
    started = perf_counter()
    output_dir.mkdir(parents=True, exist_ok=False)
    worker_script = str(Path(__file__).with_name("parallel_test_worker.py").resolve())
    inventory_path = output_dir / "inventory.json"
    selection = ("-m", markexpr) if markexpr is not None else ()
    collection_code = await run_process(
        root=root,
        log_path=output_dir / "collection.log",
        arguments=(
            worker_script,
            "--report",
            str(inventory_path),
            "--collect-only",
            "-q",
            "-o",
            f"cache_dir={output_dir / 'collection-cache'}",
            *selection,
        ),
    )
    if collection_code:
        raise ValueError(
            f"Collection failed ({collection_code}); see {output_dir / 'collection.log'}"
        )
    inventory = json.loads(inventory_path.read_text())["inventory"]
    nodeids = [item["nodeid"] for item in inventory]
    if len(nodeids) != len(set(nodeids)):
        raise ValueError("Collected inventory contains duplicate nodeids")
    weights: dict[str, float] = {}
    for item in inventory:
        module = item["nodeid"].split("::", 1)[0]
        weights[module] = weights.get(module, 0) + item["weight"]
    if timings is not None:
        measured: dict[str, float] = {}
        module_names = {
            module: module.removesuffix(".py").replace("/", ".") for module in weights
        }
        for case in ET.parse(timings).iter("testcase"):
            classname = case.get("classname", "")
            for module, name in module_names.items():
                if classname == name or classname.startswith(name + "."):
                    measured[module] = measured.get(module, 0) + float(
                        case.get("time", "0")
                    )
                    break
        weights.update(measured)
    assignments: list[list[str]] = [[] for _ in range(min(workers, len(weights)))]
    loads = [0.0] * len(assignments)
    for module in sorted(weights, key=lambda name: (-weights[name], name)):
        index = min(range(len(loads)), key=loads.__getitem__)
        assignments[index].append(module)
        loads[index] += weights[module]

    async def run_worker(index: int, modules: list[str]) -> GroupResult:
        name = f"worker-{index + 1}"
        assignment = output_dir / f"{name}-assignment.json"
        assignment.write_text(
            json.dumps({"inventory": nodeids, "modules": modules}, indent=2) + "\n"
        )
        worker_started = perf_counter()
        code = await run_process(
            root=root,
            log_path=output_dir / f"{name}.log",
            arguments=(
                worker_script,
                "--report",
                str(output_dir / f"{name}.json"),
                "--assignment",
                str(assignment),
                "-q",
                "--durations=0",
                "-o",
                f"cache_dir={output_dir / (name + '-cache')}",
                f"--basetemp={output_dir / (name + '-tmp')}",
                f"--junitxml={output_dir / (name + '.xml')}",
                *selection,
            ),
        )
        return GroupResult(name, perf_counter() - worker_started, code)

    tasks = [
        asyncio.create_task(run_worker(index, modules))
        for index, modules in enumerate(assignments)
    ]
    try:
        results = tuple(await asyncio.gather(*(asyncio.shield(task) for task in tasks)))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    executed: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for result in results:
        path = output_dir / f"{result.group}.json"
        if path.exists():
            outcomes = json.loads(path.read_text())["outcomes"]
            executed.extend(outcomes)
            for nodeid, outcome in outcomes.items():
                if outcome == "skipped":
                    skipped.append(nodeid)
                elif outcome != "passed":
                    failed.append(nodeid)
    counts = Counter(executed)
    coverage = {
        "collected": len(nodeids),
        "executed": len(executed),
        "missing": sorted(set(nodeids) - counts.keys()),
        "duplicates": sorted(nodeid for nodeid, count in counts.items() if count > 1),
        "unexpected": sorted(counts.keys() - set(nodeids)),
        "skipped": sorted(skipped),
        "failed": sorted(failed),
    }
    summary = {
        "wall_seconds": perf_counter() - started,
        "groups": [asdict(result) for result in results],
        "workers": workers,
        "coverage": coverage,
        "success": bool(nodeids)
        and all(result.returncode == 0 for result in results)
        and not any(
            coverage[key]
            for key in ("missing", "duplicates", "unexpected", "skipped", "failed")
        ),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, choices=(1, 2, 4), default=4)
    parser.add_argument("--suite", choices=("optimized", "full"), default="optimized")
    parser.add_argument(
        "-m", "--markexpr", help="Pytest marker expression (full suite only)"
    )
    parser.add_argument(
        "--timings",
        type=Path,
        help="Prior one-worker run's worker-1.xml for module balancing",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=os.environ.get("TEST_OUTPUT_DIR") or None,
        help="New directory for logs, JUnit and caches (default: TEST_OUTPUT_DIR or temporary)",
    )
    args = parser.parse_args()
    if args.markexpr is not None and args.suite != "full":
        parser.error("-m/--markexpr requires --suite full")
    output_dir = (
        args.output_dir.resolve()
        if args.output_dir
        else Path(tempfile.mkdtemp(prefix="optimized-tests-")) / "results"
    )
    print(f"Test artifacts: {output_dir}", flush=True)
    started = perf_counter()
    try:
        if args.suite == "full":
            summary = asyncio.run(
                run_full_suite(
                    root=Path(__file__).resolve().parents[1],
                    output_dir=output_dir,
                    workers=args.workers,
                    timings=args.timings,
                    markexpr=args.markexpr,
                )
            )
            print(json.dumps(summary, indent=2))
            return int(not summary["success"])
        results = asyncio.run(
            run_groups(
                root=Path(__file__).resolve().parents[1],
                output_dir=output_dir,
                workers=args.workers,
            )
        )
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, ET.ParseError) as exc:
        print(f"Cannot run test groups: {exc}", file=sys.stderr)
        return 1
    summary = {
        "wall_seconds": perf_counter() - started,
        "groups": [asdict(result) for result in results],
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return int(any(result.returncode != 0 for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
