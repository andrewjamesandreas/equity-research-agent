"""Record the checkout's parser measurements in Postgres and compare them with live."""

import argparse
import asyncio
from hashlib import sha256
import subprocess
from uuid import UUID

from sqlalchemy.orm import Session

from evaluation.common import db as db_sessions
from evaluation.common import provenance as common_provenance
from evaluation.sec_parser import corpus, git_targets, provenance, report, revisions
from evaluation.sec_parser import run, runs
from evaluation.sec_parser.report import CohortReport, Verdict, VerdictKind
from database.documents.parser_evaluations import ParserEvaluationRun


def live_run(db: Session, workers: int) -> ParserEvaluationRun:
    """Return the run of the commit this change started from, scored with this
    checkout's scorer and labels.

    Raises:
        ValueError: The base commit cannot be resolved from `origin/main`.
    """
    revision = git_targets.live_base()
    print(
        f"Base {revision[:12]} (merge-base with {git_targets.LIVE_TARGET})", flush=True
    )
    with revisions.snapshot(revision, corpus.DATA) as folder:
        return runs.recorded_revision(db, folder, revision, workers)


def working_tree_state() -> str:
    """Fingerprint the checkout, including uncommitted and untracked changes."""
    state = sha256()
    state.update(common_provenance.checkout_revision().encode())
    for command in (
        ["git", "diff", "HEAD", "--binary"],
        ["git", "status", "--porcelain", "--untracked-files=all"],
    ):
        state.update(subprocess.check_output(command))
    return state.hexdigest()


def checkpoint(
    db: Session, change: str, policy_version: str, workers: int, fetch: bool
) -> ParserEvaluationRun:
    """Record the checkout's measurements and compare its training findings with
    the commit it started from.

    Raises:
        ValueError: The checkout changed during measurement, or the live run
            used a different scorer version or filings, or lacks training results.
    """
    inputs = {name: cohort.load() for name, cohort in corpus.COHORTS.items()}
    if fetch:
        for cohort, (cases, _) in inputs.items():
            asyncio.run(corpus.fetch_missing(cases, corpus.COHORTS[cohort].cache))
    policy = run.resolve_policy(policy_version)
    live = live_run(db, workers)
    state = working_tree_state()
    identity = provenance.measurement_identity(
        common_provenance.checkout_revision(),
        bool(git_targets.git("status", "--porcelain")),
        policy,
        {cohort: checksum for cohort, (_, checksum) in inputs.items()},
    )
    report.require_comparable(
        provenance.identity_comparability(live.identity),
        provenance.identity_comparability(identity),
    )
    live_training = runs.stored_report(live, "training")
    if live_training is None or live_training.findings is None:
        raise ValueError(f"Missing training results in live run {live.id}")

    def measure(cohort_name: str) -> CohortReport:
        cohort = corpus.COHORTS[cohort_name]
        cases, checksum = inputs[cohort_name]
        measured = run.measure(
            cases, checksum, cohort.cache, policy, workers, final=cohort.final
        )
        if working_tree_state() != state:
            raise ValueError("Candidate changed during evaluation")
        if cohort.final:
            return measured
        changes = report.compare_to_reference(live_training, measured)
        return measured.model_copy(update={"comparison": changes})

    row = runs.record_run(db, identity, change, measure)
    base = live.identity["revision"]
    verdict = new_findings_verdict(row)
    runs.add_comparison(
        db,
        row,
        live,
        target=git_targets.LIVE_TARGET,
        baseline_revision=base,
        verdict=verdict,
    )
    db.commit()
    print(f"Compared with base {base[:12]}: {verdict.label}")
    return row


def new_findings_verdict(row: ParserEvaluationRun) -> Verdict:
    """Whether any training filing of a recorded checkpoint gained a finding compared with live."""
    training = runs.stored_report(row, "training")
    changes = training.finding_changes if training else {}
    return Verdict(VerdictKind.NEW_TRAINING_FINDINGS, report.has_new_findings(changes))


def main(argv: list[str] | None = None) -> int:
    """Record a checkpoint, or show a saved one, and return its exit status."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("change", nargs="?")
    cli.add_argument("--show", type=UUID, help="Read a saved checkpoint by run ID")
    cli.add_argument(
        "--policy", choices=run.POLICY_VERSIONS, default=run.DEFAULT_POLICY_VERSION
    )
    cli.add_argument("--workers", type=int, default=4)
    cli.add_argument("--fetch", action="store_true")
    args = cli.parse_args(argv)
    if bool(args.show) == bool((args.change or "").strip()) or args.workers < 1:
        cli.error(
            "Supply a change description or --show RUN_ID, and a positive worker count."
        )
    with db_sessions.evaluation_session() as db:
        if args.show:
            row = db.get(ParserEvaluationRun, args.show)
            if row is None:
                cli.error("Unknown run ID")
        else:
            row = checkpoint(db, args.change, args.policy, args.workers, args.fetch)
        runs.print_run(row)
        regressed = new_findings_verdict(row).regression
        return int(row.status != "completed" or regressed)


if __name__ == "__main__":
    raise SystemExit(main())
