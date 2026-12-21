"""Label a parser measurement with the inputs that decide its scores."""

from collections.abc import Mapping
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal, TypedDict

from evaluation.common import provenance as common_provenance
from evaluation.sec_parser import report, score
from app.services.documents.regulatory_filings import policies
from app.services.documents.sec_edgar import filing_parsers


class ReportLabels(TypedDict):
    """Labels at the head of every cohort report."""

    format: Literal[1]
    corpus_sha256: str
    parser_sha256: str
    scorer_version: int
    tiktoken_version: str
    policy: dict[str, Any]


def report_labels(corpus_sha256: str, policy: policies.ChunkingPolicy) -> ReportLabels:
    """Return the labels of a cohort report measured in this process."""
    return ReportLabels(
        format=1,
        corpus_sha256=corpus_sha256,
        parser_sha256=common_provenance.file_sha256(Path(filing_parsers.__file__)),
        scorer_version=score.SCORER_VERSION,
        tiktoken_version=version("tiktoken"),
        policy=policy.model_dump(mode="json"),
    )


def measurement_identity(
    revision: str, dirty: bool, policy: policies.ChunkingPolicy, corpora: dict[str, str]
) -> dict:
    """Return the labels a recorded run is stored and reused under.

    Args:
        revision: Git commit of the measured parser.
        dirty: Whether uncommitted changes were measured with that commit.
        policy: Chunking policy used by the measured parser.
        corpora: Filings digest of each cohort, keyed by cohort name.
    """
    return {
        "revision": revision,
        "dirty": dirty,
        "scorer_version": score.SCORER_VERSION,
        "corpora": corpora,
        "policy": policy.model_dump(mode="json"),
        "tiktoken_version": version("tiktoken"),
    }


def identity_comparability(identity: Mapping[str, Any]) -> report.Comparability:
    """Return what another recorded run must share to be compared with this one."""
    return report.Comparability(identity.get("scorer_version"), identity.get("corpora"))
