"""Replay pinned SEC documents locally and compare per-filing failures across revisions."""

import argparse
import asyncio
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import partial
import json
from pathlib import Path

from evaluation.common import provenance as common_provenance
from evaluation.common.output import write_evaluation_json
from evaluation.sec_parser import corpus, git_targets, provenance, report, revisions
from evaluation.sec_parser.corpus import Cohort, Filing
from evaluation.sec_parser.report import CohortReport
from evaluation.sec_parser.score import Score, evaluate, findings, is_exact_outline
from app.services.documents.regulatory_filings import policies

POLICY_VERSIONS = tuple(release.version for release in policies.SEC_PARSER_RELEASES)
DEFAULT_POLICY_VERSION = policies.CURRENT_SEC_PARSER_RELEASE.version


def resolve_policy(name: str) -> policies.ChunkingPolicy:
    """Return a supported `sec_document` release's policy, or raise RetiredSecParserError."""
    return policies.sec_parser_release(name).policy


def replay(case: Filing, *, cache: Path, policy: policies.ChunkingPolicy) -> Score:
    """Score one filing's verified original with the given production policy."""
    return evaluate(
        corpus.read_verified(case, cache),
        case.form,
        policy,
        case.probes,
        expected=case.expected,
        ordered=case.ordered_outline,
    )


def totals(cases: list[Filing], scores: list[Score]) -> dict[str, dict[str, int]]:
    """Return denominators by cohort, form, size and label source."""
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    for case, result in zip(cases, scores, strict=True):
        keys = ["all", case.split, case.form, case.label_source]
        if case.asset_band:
            keys.append(case.asset_band)
        counts = {
            "filings": 1,
            "with_findings": int(bool(findings(result))),
            "outline_labelled": int(case.expected is not None),
            "exact_outlines": int(
                case.expected is not None and is_exact_outline(result)
            ),
            "body_labelled": int(bool(case.probes)),
            "expected_items": result["expected_items"],
            "recovered_items": result["recovered_items"],
            "missing_items": len(result["missing_items"]),
            "unexpected_items": len(result["unexpected_items"]),
            "expected_probes": result["expected_probes"],
            "placed_probes": result["placed_probes"],
            "missing_probes": len(result["missing_probes"]),
            "misassigned_probes": len(result["misassigned_probes"]),
            "execution_errors": int(result["error"] is not None),
            "empty_filings": int(result["empty"]),
            "duplicate_positions": len(result["duplicate_positions"]),
            "chunks": result["chunks"],
            "offsets_verified": result["offsets_verified"],
        }
        for key in keys:
            groups[key].update(counts)
    return {key: dict(values) for key, values in groups.items()}


def measure(
    cases: list[Filing],
    corpus_hash: str,
    cache: Path,
    policy: policies.ChunkingPolicy,
    workers: int,
    *,
    final: bool,
) -> CohortReport:
    """Score one cohort and expose only aggregate results for the final holdout."""
    with ProcessPoolExecutor(max_workers=workers) as pool:
        scores = list(pool.map(partial(replay, cache=cache, policy=policy), cases))
    labels = provenance.report_labels(corpus_hash, policy)
    summary = totals(cases, scores)
    if final:
        return CohortReport(**labels, summary=summary)
    return CohortReport(
        **labels,
        findings={
            case.accession: findings(result)
            for case, result in zip(cases, scores, strict=True)
        },
        summary=summary,
        filings={
            case.accession: {
                "issuer": case.issuer,
                "split": case.split,
                "form": case.form,
                "asset_band": case.asset_band,
                "labels": case.label_source,
                **result,
            }
            for case, result in zip(cases, scores, strict=True)
        },
    )


def live_report(cache: Path, workers: int, split: str | None) -> CohortReport:
    """Replay the merge-base with `origin/main` using this checkout's scorer and labels."""
    revision = git_targets.live_base()
    print(f"Base {revision[:12]} (merge-base with {git_targets.LIVE_TARGET})")
    with revisions.snapshot(revision, corpus.DATA) as folder:
        measured = revisions.measure(
            folder,
            revision,
            corpus.COHORTS["training"],
            workers,
            cache=cache,
            split=split,
        )
    return measured.model_copy(update={"revision": revision})


def main(argv: list[str] | None = None) -> int:
    """Run all selected cases and fail on findings or, with a reference, regressions."""
    cli = _argument_parser()
    args = cli.parse_args(argv)
    if args.workers < 1:
        cli.error("--workers must be positive")
    if args.final_holdout and (
        args.split or args.compare is not None or args.write_reference
    ):
        cli.error("--final-holdout requires the full cohort and aggregate output")
    cohort = corpus.COHORTS["test" if args.final_holdout else "training"]
    cache = args.cache or cohort.cache
    output = args.output or cohort.report_path
    cases, corpus_hash = selected_filings(cohort, args.split)
    if not cases:
        cli.error("Empty selection")
    if args.fetch:
        asyncio.run(corpus.fetch_missing(cases, cache))
    policy = resolve_policy(args.policy)
    measured = measure(
        cases, corpus_hash, cache, policy, args.workers, final=cohort.final
    ).model_copy(update={"revision": common_provenance.checkout_revision()})
    if cohort.final:
        _publish(measured, output)
        return int(bool(measured.headline["execution_errors"]))
    if args.compare is None:
        failed = bool(measured.headline["with_findings"])
        compared = measured
    else:
        prior = (
            _read_reference(Path(args.compare))
            if args.compare
            else live_report(cache, args.workers, args.split)
        )
        compared = _compare_with(prior, measured)
        failed = report.has_new_findings(compared.finding_changes)
    if args.write_reference:
        write_evaluation_json(args.write_reference, measured.reference().to_json())
    _publish(compared, output)
    return int(failed)


def _argument_parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--fetch",
        action="store_true",
        help="Download missing checksum-pinned SEC originals before scoring",
    )
    cli.add_argument("--cache", type=Path)
    cli.add_argument(
        "--final-holdout",
        action="store_true",
        help="Measure a frozen candidate on unseen issuers and write aggregate results only",
    )
    cli.add_argument(
        "--policy", choices=POLICY_VERSIONS, default=DEFAULT_POLICY_VERSION
    )
    cli.add_argument("--workers", type=int, default=4)
    cli.add_argument("--split", choices=("incident", "control", "heldout", "existing"))
    cli.add_argument("--output", type=Path)
    cli.add_argument(
        "--compare",
        nargs="?",
        const="",
        metavar="REFERENCE",
        help="Compare to the merge-base with origin/main, re-scored with this checkout, or to a supplied report",
    )
    cli.add_argument(
        "--write-reference",
        type=Path,
        help="Write compact per-accession findings for subsequent comparisons",
    )
    return cli


def selected_filings(cohort: Cohort, split: str | None) -> tuple[list[Filing], str]:
    """Return the cohort's filings, limited to one development split if given."""
    cases, corpus_hash = cohort.load()
    if split:
        cases = [case for case in cases if case.split == split]
    return cases, corpus_hash


def _read_reference(path: Path) -> CohortReport:
    return CohortReport.model_validate_json(path.read_bytes())


def _compare_with(prior: CohortReport, measured: CohortReport) -> CohortReport:
    report.require_comparable(prior.comparability, measured.comparability)
    if prior.revision is None:
        raise ValueError("The reference report does not name its revision")
    changes = report.compare_to_reference(prior, measured)
    print(
        "Filings with new findings:",
        sum(bool(change["new"]) for change in changes.values()),
    )
    return measured.model_copy(
        update={
            "comparison": report.ReferenceComparison(
                reference_revision=prior.revision,
                reference_policy=prior.policy,
                changes=changes,
            )
        }
    )


def _publish(measured: CohortReport, output: Path) -> None:
    write_evaluation_json(output, measured.to_json())
    print(json.dumps(measured.headline, indent=2))
    print("Report:", output)


if __name__ == "__main__":
    raise SystemExit(main())
