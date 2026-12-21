"""Record parser runs and their comparisons in Postgres, and read them back."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from evaluation.common import provenance as common_provenance
from evaluation.sec_parser import corpus, revisions
from evaluation.sec_parser.report import CohortReport, Verdict
from database.documents.parser_evaluations import (
    ParserEvaluationComparison,
    ParserEvaluationRun,
)


def record_run(
    db: Session,
    identity: dict,
    change: str,
    measure: Callable[[str], CohortReport],
) -> ParserEvaluationRun:
    """Measure and record both cohorts, committing each as it finishes.

    Any failure, including a filing's execution error (ValueError), marks the
    run failed, keeps committed cohorts, and propagates.
    """
    row = ParserEvaluationRun(
        change=change,
        identity=identity,
        identity_digest=common_provenance.spaced_ascii_json_digest(identity),
        status="running",
    )
    db.add(row)
    db.commit()
    print(f"Parser evaluation {row.id}", flush=True)
    try:
        training = measure("training")
        row.training = training.to_json()
        db.commit()
        test = measure("test")
        row.test = test.to_json()
        if any(report.headline["execution_errors"] for report in (training, test)):
            row.error = "One or more filings had execution errors"
            row.status = "failed"
        else:
            row.status = "completed"
        row.finished_at = datetime.now(UTC)
        db.commit()
    except BaseException as exc:
        db.rollback()
        row.status = "failed"
        row.error = f"{type(exc).__name__}: {exc}"[:2000]
        row.finished_at = datetime.now(UTC)
        try:
            db.commit()
        except SQLAlchemyError as write_error:
            db.rollback()
            exc.add_note(
                f"Could not record failure status ({type(write_error).__name__})"
            )
        raise
    if row.error:
        raise ValueError(row.error)
    return row


def recorded_revision(
    db: Session, folder: Path, revision: str, workers: int
) -> ParserEvaluationRun:
    """Return a completed run with the revision's labels, measuring it if there is none."""
    identity = revisions.identity(folder, revision)
    saved = db.scalars(
        select(ParserEvaluationRun)
        .where(
            ParserEvaluationRun.status == "completed",
            ParserEvaluationRun.identity_digest
            == common_provenance.spaced_ascii_json_digest(identity),
        )
        .order_by(ParserEvaluationRun.finished_at.desc())
        .limit(1)
    ).first()
    if saved:
        print(f"Reusing {saved.id} for {revision[:12]}", flush=True)
        return saved

    def measure(cohort: str) -> CohortReport:
        return revisions.measure(folder, revision, corpus.COHORTS[cohort], workers)

    return record_run(db, identity, f"Evaluate committed parser {revision}", measure)


def stored_report(row: ParserEvaluationRun, cohort: str) -> CohortReport | None:
    """Return a run's report of one cohort, or None if it was not recorded."""
    stored = row.training if cohort == "training" else row.test
    return None if stored is None else CohortReport.model_validate(stored)


def add_comparison(
    db: Session,
    candidate: ParserEvaluationRun,
    baseline: ParserEvaluationRun,
    *,
    target: str,
    baseline_revision: str,
    verdict: Verdict,
) -> None:
    """Stage the comparison row. The caller commits."""
    db.add(
        ParserEvaluationComparison(
            candidate_id=candidate.id,
            baseline_id=baseline.id,
            target=target,
            baseline_revision=baseline_revision,
            verdict=verdict.label,
        )
    )


def print_run(row: ParserEvaluationRun) -> None:
    """Print a run's labels and each cohort's headline counts."""
    print(f"Run {row.id} ({row.status})  {row.change}")
    elapsed = row.finished_at - row.started_at if row.finished_at else "in progress"
    print(
        f"Revision {row.identity['revision']}  dirty={row.identity['dirty']}  "
        f"policy={row.identity['policy']['version']}  elapsed={elapsed}"
    )
    print(
        "Cohort     Flagged/filings   Exact/labelled outlines   Placed/labelled passages"
    )
    for cohort in corpus.COHORTS:
        recorded = stored_report(row, cohort)
        if recorded is None:
            continue
        n = recorded.headline
        print(
            f"{cohort:9}  {n['with_findings']}/{n['filings']}               "
            f"{n['exact_outlines']}/{n['outline_labelled']}                     "
            f"{n['placed_probes']}/{n['expected_probes']}"
        )
    if row.error:
        print(row.error)
