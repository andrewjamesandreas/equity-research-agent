"""Pin the digests that saved evaluation runs are stored and verified under.

Changing any expected value here orphans saved runs: their recorded digests
would no longer match what the code recomputes.
"""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path


from app.domain.contract_types import canonical_content_digest, canonical_json
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionFailure,
)
from evaluation.common import provenance
from evaluation.sec_extraction.records import CaseMeasurement
from evaluation.sec_extraction.fixtures import load_reviewed_fixtures

FIXTURES = Path(__file__).parents[1] / "fixtures/sec_extraction/fixtures.yaml"

# Unsorted keys, nested values, non-ASCII text and a float exercise every
# choice the encodings make.
REQUEST = {
    "prompt": "Revenue grew — see “Item 7” for détails",
    "instructions": "Cite spans.",
    "output_schema": {"type": "object", "required": ["b", "a"]},
    "prepared_input": {"spans": [{"end": 4, "start": 0}], "ratio": 0.5, "x": None},
}
REQUEST_DIGEST = "ee5fcee13031443e983fb59259a2d33924d4b121b5913a72cd32da5477441f8d"


def test_extraction_input_digest_is_compact_sorted_unescaped_json():
    assert canonical_content_digest(REQUEST) == REQUEST_DIGEST


def test_extraction_input_digest_keeps_the_input_snapshot_content_digest():
    snapshot = load_reviewed_fixtures(FIXTURES).cases[0].question_input()

    digest = canonical_content_digest(snapshot.model_dump(mode="json"))

    assert digest == "aa361c1e2c31c95df872f4ab00b29b8124059ff222d501d42399972936b937c4"


def test_measurement_digest_covers_every_field_but_itself():
    case = load_reviewed_fixtures(FIXTURES).cases[0]
    moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    failure = QuestionExecutionFailure(
        failure_type="timeout",
        error_type="TimeoutError",
        message="Timed out — retry later",
        started_at=moment,
        completed_at=moment,
        provider_retry_count=0,
        output_retry_count=1,
        provider_latency_ms=0.5,
        model_usage={"input_tokens": 10},
        attempts=(),
    )

    measurement = CaseMeasurement(
        case=case,
        input=case.question_input(),
        assessment=None,
        failure=failure,
        elapsed_ms=12.5,
        estimated_cost_usd=0.25,
        reported_models=("model-é",),
    )

    assert (
        measurement.output_digest
        == "0571bb0608bfa6bd2026f56c799736b3c6302cac91a8aec5d2b4b63e9cb02454"
    )


def test_memo_artifact_bytes_are_compact_sorted_unescaped_json():
    encoded = canonical_json(REQUEST)

    assert sha256(encoded).hexdigest() == REQUEST_DIGEST


def test_parser_identity_digest_uses_spaced_ascii_json():
    identity = {"revision": "abc", "dirty": False, "corpora": {"10-K": "é"}, "n": 1.5}

    digest = provenance.spaced_ascii_json_digest(identity)

    assert digest == "a42affee3f614e9b1354534691b916d71ced949e138f79a966b8216af7058ac8"
