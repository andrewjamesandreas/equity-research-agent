"""Compare two committed production parsers on one frozen benchmark."""

import argparse
import subprocess
import sys
import tarfile

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from evaluation.sec_parser.git_targets import (
    MergeTarget,
    commit,
    git,
    target_branch,
)
from evaluation.common import db as db_sessions
from evaluation.sec_parser import corpus, provenance, report, revisions, runs
from evaluation.sec_parser.report import Verdict, VerdictKind
from database.documents.parser_evaluations import ParserEvaluationRun

METRICS = (
    ("Flagged filings", "with_findings", "filings", -1),
    ("Exact outlines", "exact_outlines", "outline_labelled", 1),
    ("Correctly placed passages", "placed_probes", "expected_probes", 1),
)


def scorecard(before: dict, after: dict) -> tuple[Verdict, list[str]]:
    """Compare headlines by cohort; only a worse holdout is a regression.

    Raises:
        ValueError: A measure has different denominators on the two sides.
    """
    lines = [f"{'Measure':26} {'Training':23} Holdout"]
    regression = False
    for label, metric, denominator, direction in METRICS:
        cells = []
        for cohort in ("training", "test"):
            old, new = before[cohort], after[cohort]
            if old[denominator] != new[denominator]:
                raise ValueError(f"Different {cohort} denominators for {label}")
            cells.append(
                f"{old[metric]}/{old[denominator]} -> {new[metric]}/{new[denominator]}"
            )
            if cohort == "test" and direction * (new[metric] - old[metric]) < 0:
                regression = True
        lines.append(f"{label:26} {cells[0]:23} {cells[1]}")
    return Verdict(VerdictKind.WORSE_HOLDOUT_SCORECARD, regression), lines


def compare_commits(
    db: Session,
    candidate: str,
    target: str,
    workers: int,
    *,
    target_name: str | None = None,
) -> Verdict:
    """Record both commits' runs, scored by the candidate's harness, and compare them."""
    base_id, head_id = commit(target), commit(candidate)
    target_name = target_name or target
    before, after = _recorded_pair(db, base_id, head_id, workers)
    report.require_comparable(
        provenance.identity_comparability(before.identity),
        provenance.identity_comparability(after.identity),
    )
    verdict, lines = scorecard(_headlines(before), _headlines(after))
    runs.add_comparison(
        db,
        after,
        before,
        target=target_name,
        baseline_revision=base_id,
        verdict=verdict,
    )
    db.commit()
    print(
        f"Parser evaluation: {verdict.label.upper()}\n"
        f"Target {target_name} ({base_id[:12]}) -> candidate {head_id[:12]}"
    )
    print(*lines, sep="\n")
    return verdict


def _recorded_pair(
    db: Session, base_id: str, head_id: str, workers: int
) -> tuple[ParserEvaluationRun, ParserEvaluationRun]:
    """Return the base and candidate runs.

    The base runs the candidate's harness. A candidate that predates the
    benchmark gets the installed one.
    """
    with revisions.snapshot(head_id) as head:
        harness = head / revisions.PACKAGE
        if not harness.exists():
            revisions.install_harness(head, corpus.DATA)
        after = runs.recorded_revision(db, head, head_id, workers)
        if base_id == head_id:
            return after, after
        with revisions.snapshot(base_id, harness) as base:
            return runs.recorded_revision(db, base, base_id, workers), after


def _headlines(row: ParserEvaluationRun) -> dict[str, dict[str, int]]:
    headlines = {}
    for cohort in corpus.COHORTS:
        recorded = runs.stored_report(row, cohort)
        if recorded is None:
            raise ValueError(f"Missing results in run {row.id}")
        headlines[cohort] = recorded.headline
    return headlines


def compare_to_target(candidate: str, target: MergeTarget, workers: int = 4) -> Verdict:
    """Compare a candidate commit with its merge target in a new session."""
    with db_sessions.evaluation_session() as db:
        return compare_commits(
            db, candidate, target.ref, workers, target_name=target.name
        )


def main(argv: list[str] | None = None) -> int:
    """Compare two commits; exit 1 on a regression and 2 when incomplete."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--candidate", default="HEAD")
    cli.add_argument("--branch")
    cli.add_argument("--base")
    cli.add_argument("--workers", type=int, default=4)
    args = cli.parse_args(argv)
    if args.workers < 1:
        cli.error("--workers must be positive")
    try:
        if not args.base and not args.branch and args.candidate != "HEAD":
            raise ValueError(
                "Supply --branch or --base for an explicit candidate revision"
            )
        target = (
            MergeTarget(args.base, args.base)
            if args.base
            else target_branch(args.branch or git("symbolic-ref", "--short", "HEAD"))
        )
        verdict = compare_to_target(args.candidate, target, args.workers)
    except (
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        SQLAlchemyError,
        tarfile.TarError,
    ) as exc:
        print(f"Parser evaluation INCOMPLETE: {exc}", file=sys.stderr)
        return 2
    return int(verdict.regression)


if __name__ == "__main__":
    raise SystemExit(main())
