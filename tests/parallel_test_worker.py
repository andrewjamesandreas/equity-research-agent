"""Collect the ordinary suite before applying a runner-owned module assignment.

Invoked by run_optimized_test_groups.py, never loaded by ordinary pytest.
Full collection preserves import-time ORM registration across isolated processes.
"""

import argparse
import json
from pathlib import Path

import pytest


class SuiteReport:
    def __init__(self, report: Path, assignment: Path | None):
        self.path = report
        self.assignment = json.loads(assignment.read_text()) if assignment else None
        self.inventory: list[dict] = []
        self.selected: list[str] = []
        self.outcomes: dict[str, str] = {}
        self.durations: dict[str, float] = {}

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(self, config, items):
        # Run after normal marking/filtering hooks, with every module imported.
        yield
        self.inventory = [
            {
                "nodeid": item.nodeid,
                "weight": (
                    1.4
                    if getattr(item, "callspec", None)
                    and item.callspec.params.get("get_session") == "committed"
                    else 0.5
                    if "postgres_container" in item.fixturenames
                    else 0.03
                ),
            }
            for item in items
        ]
        if self.assignment is not None:
            expected = self.assignment["inventory"]
            if [item.nodeid for item in items] != expected:
                raise pytest.UsageError(
                    "Worker collection differs from runner inventory"
                )
            modules = set(self.assignment["modules"])
            selected, deselected = [], []
            for item in items:
                (
                    selected if item.nodeid.split("::", 1)[0] in modules else deselected
                ).append(item)
            items[:] = selected
            config.hook.pytest_deselected(items=deselected)
        self.selected = [item.nodeid for item in items]

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_logreport(self, report):
        if report.failed or report.skipped:
            self.outcomes[report.nodeid] = report.outcome
        elif report.when == "call":
            self.outcomes.setdefault(report.nodeid, "passed")

        if not isinstance(report, pytest.SubtestReport):
            self.durations[report.nodeid] = (
                self.durations.get(report.nodeid, 0) + report.duration
            )
            return (yield)

        # JUnit sums every report for the node. A subtest adds no time beyond
        # its parent call; retain the original value on the individual report.
        duration = report.duration
        report.duration = 0.0
        try:
            return (yield)
        finally:
            report.duration = duration

    def pytest_sessionfinish(self, session, exitstatus):
        self.path.write_text(
            json.dumps(
                {
                    "inventory": self.inventory,
                    "selected": self.selected,
                    "outcomes": self.outcomes,
                    "durations": self.durations,
                    "exitstatus": int(exitstatus),
                },
                indent=2,
            )
            + "\n"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--assignment", type=Path)
    args, pytest_args = parser.parse_known_args()
    return int(
        pytest.main(pytest_args, plugins=[SuiteReport(args.report, args.assignment)])
    )


if __name__ == "__main__":
    raise SystemExit(main())
