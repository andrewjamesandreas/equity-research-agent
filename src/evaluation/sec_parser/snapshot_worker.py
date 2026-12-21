"""Measure an archived parser with the comparison's frozen evaluation package.

The policy is the revision's current `sec_document` release, as in `run`.
"""

import argparse
from pathlib import Path

from evaluation.common.output import write_evaluation_json
from evaluation.sec_parser import corpus, provenance, run


def main() -> None:
    """Write the revision's run identity, or one cohort's report, as JSON."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("operation", choices=["identity", *corpus.COHORTS])
    cli.add_argument("revision")
    cli.add_argument("cache", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--workers", type=int, required=True)
    cli.add_argument("--split", help="Replay one development split only")
    args = cli.parse_args()
    policy = run.resolve_policy(run.DEFAULT_POLICY_VERSION)
    if args.operation == "identity":
        corpora = {name: cohort.load()[1] for name, cohort in corpus.COHORTS.items()}
        result = provenance.measurement_identity(args.revision, False, policy, corpora)
    else:
        cohort = corpus.COHORTS[args.operation]
        cases, checksum = run.selected_filings(cohort, args.split)
        result = run.measure(
            cases, checksum, args.cache, policy, args.workers, final=cohort.final
        ).to_json()
    write_evaluation_json(args.output, result)


if __name__ == "__main__":
    main()
