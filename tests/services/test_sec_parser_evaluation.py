from hashlib import sha256
from types import SimpleNamespace

import pytest

from evaluation.sec_parser import provenance, report, score
from evaluation.sec_parser.report import CohortReport
from evaluation.sec_parser.score import evaluate, findings
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
)

POLICY = CURRENT_SEC_PARSER_RELEASE.policy
# Update together with the pinned results below, raising score.SCORER_VERSION.
PINNED_SCORER_VERSION = 1
CLEAN_SCORE = {
    "error": None,
    "paths": [],
    "chunks": 0,
    "offsets_verified": 0,
    "invalid_offsets": [],
    "duplicate_positions": [],
    "duplicate_sections": [],
    "empty": False,
    "missing_items": [],
    "unexpected_items": [],
    "wrong_order": False,
    "recovered_items": 0,
    "expected_items": 0,
    "placed_probes": 0,
    "expected_probes": 0,
    "missing_probes": [],
    "misassigned_probes": {},
}
DECODE_ERROR = (
    "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff in position 0: "
    "invalid start byte"
)


def cohort_report(counts=None, findings=None) -> CohortReport:
    return CohortReport(
        corpus_sha256="filings",
        parser_sha256="parser",
        scorer_version=score.SCORER_VERSION,
        tiktoken_version="tokenizer",
        policy=POLICY.model_dump(mode="json"),
        summary={"all": {"execution_errors": 0} | (counts or {})},
        findings=findings,
    )


def parser_output(sections: list[tuple[str, str]]):
    """Return a fixed `parse_and_chunk` with one valid chunk per section."""

    def parse_and_chunk(html, *, form_type, policy, context):
        chunks = [
            SimpleNamespace(
                chunk_metadata=SimpleNamespace(
                    section_path=path,
                    start_offset=0,
                    end_offset=len(text),
                    document_sha256=context.document_sha256,
                    chunk_content_sha256=sha256(text.encode()).hexdigest(),
                ),
                chunk_payload=SimpleNamespace(chunk_content=text, chunk_index=0),
            )
            for path, text in sections
        ]
        document = SimpleNamespace(
            sections=[SimpleNamespace(path=path, text=text) for path, text in sections]
        )
        return document, chunks

    return parse_and_chunk


@pytest.mark.parametrize(
    ("raw", "sections", "probes", "expected", "ordered", "result", "failures"),
    [
        pytest.param(
            b"<p>Filing</p>",
            [("part_ii_item_5", "Board vote."), ("part_ii_item_6", "Audit agreement.")],
            {
                "part_ii_item_5": ["Audit agreement."],
                "part_ii_item_6": ["Absent passage."],
            },
            ["part_ii_item_5", "part_ii_item_6"],
            True,
            CLEAN_SCORE
            | {
                "paths": ["part_ii_item_5", "part_ii_item_6"],
                "chunks": 2,
                "offsets_verified": 2,
                "recovered_items": 2,
                "expected_items": 2,
                "expected_probes": 2,
                "missing_probes": ["part_ii_item_6 | Absent passage."],
                "misassigned_probes": {
                    "part_ii_item_5 | Audit agreement.": ["part_ii_item_6"]
                },
            },
            [
                "misassigned_probes: part_ii_item_5 | Audit agreement.",
                "missing_probes: part_ii_item_6 | Absent passage.",
            ],
            id="correct-outline-with-misassigned-and-missing-passages",
        ),
        pytest.param(
            b"<p>Filing</p>",
            [("part_ii_item_5", "First text."), ("part_ii_item_5", "Different text.")],
            {},
            None,
            False,
            CLEAN_SCORE
            | {
                "paths": ["part_ii_item_5", "part_ii_item_5"],
                "chunks": 2,
                "offsets_verified": 2,
                "duplicate_positions": ["part_ii_item_5/0"],
                "duplicate_sections": ["part_ii_item_5"],
            },
            [
                "duplicate_positions: part_ii_item_5/0",
                "duplicate_sections: part_ii_item_5",
            ],
            id="duplicate-paths-keep-valid-offsets-for-both-occurrences",
        ),
        pytest.param(
            b"\xff",
            [],
            {"part_i_item_1": ["Sales"]},
            ["part_i_item_1"],
            True,
            CLEAN_SCORE
            | {
                "error": DECODE_ERROR,
                "missing_items": ["part_i_item_1"],
                "expected_items": 1,
                "expected_probes": 1,
                "missing_probes": ["part_i_item_1 | Sales"],
            },
            [
                "missing_items: part_i_item_1",
                "missing_probes: part_i_item_1 | Sales",
                f"parser_error: {DECODE_ERROR}",
            ],
            id="decoder-failure-keeps-label-denominators",
        ),
    ],
)
def test_scoring_results_change_only_with_a_new_scorer_version(
    raw, sections, probes, expected, ordered, result, failures, monkeypatch
):
    """Fixed parser output isolates the scoring rules from parser changes."""
    monkeypatch.setattr(score.chunker, "parse_and_chunk", parser_output(sections))

    score_result = evaluate(
        raw, "10-Q", POLICY, probes, expected=expected, ordered=ordered
    )

    assert score.SCORER_VERSION == PINNED_SCORER_VERSION
    assert (score_result, findings(score_result)) == (result, failures)


def test_worker_labels_a_revision_with_scorer_version_filings_release_policy_and_tokenizer(
    tmp_path, monkeypatch
):
    from importlib.metadata import version
    import json
    import sys
    from evaluation.sec_parser import corpus, snapshot_worker

    output = tmp_path / "identity.json"
    arguments = ["identity", "a" * 40, str(tmp_path), str(output), "--workers", "1"]
    monkeypatch.setattr(sys, "argv", ["worker", *arguments])

    snapshot_worker.main()

    assert json.loads(output.read_text()) == {
        "revision": "a" * 40,
        "dirty": False,
        "scorer_version": score.SCORER_VERSION,
        "corpora": {
            "training": corpus.load_corpus()[1],
            "test": corpus.load_final_holdout()[1],
        },
        "policy": POLICY.model_dump(mode="json"),
        "tiktoken_version": version("tiktoken"),
    }


@pytest.mark.parametrize(
    "change",
    [{"scorer_version": score.SCORER_VERSION + 1}, {"corpora": {"training": "other"}}],
)
def test_runs_with_another_scorer_version_or_filings_are_not_compared(change):
    labels = provenance.measurement_identity("a" * 40, False, POLICY, {"training": "t"})

    with pytest.raises(ValueError, match="Cannot compare"):
        report.require_comparable(
            provenance.identity_comparability(labels),
            provenance.identity_comparability(labels | change),
        )


def test_comparison_reports_new_and_resolved_findings_on_the_same_filing():
    reference = cohort_report(findings={"filing": ["missing_items: item_2"]})
    candidate = cohort_report(findings={"filing": ["missing_items: item_1"]})

    assert report.compare_to_reference(reference, candidate) == {
        "filing": {
            "new": ["missing_items: item_1"],
            "resolved": ["missing_items: item_2"],
        }
    }


def test_pinned_corpus_has_three_forms_per_heldout_issuer_and_separate_incidents():
    from collections import Counter, defaultdict
    from evaluation.sec_parser.corpus import (
        load_corpus,
    )

    cases, _ = load_corpus()
    heldout = [case for case in cases if case.split == "heldout"]
    forms = defaultdict(list)
    for case in heldout:
        forms[case.cik].append(case.form)
    assert len(forms) == 30
    assert Counter(case.asset_band for case in heldout) == {
        "small": 30,
        "mid": 30,
        "large": 30,
    }
    assert all(sorted(items) == ["10-K", "10-Q", "8-K"] for items in forms.values())
    assert set(forms).isdisjoint(case.cik for case in cases if case.split != "heldout")
    by_accession = {case.accession: case for case in cases}
    assert by_accession["0001664703-19-000014"].split == "incident"
    assert len(by_accession["0001664703-19-000014"].sections["part_ii_item_5"]) >= 2
    assert all(
        any(c.asset_band == band and c.form == form and c.sections for c in heldout)
        for band in ("small", "mid", "large")
        for form in ("10-K", "10-Q", "8-K")
    )


def test_archive_delivery_change_restores_exact_bytes_and_rejects_changed_body():
    from hashlib import sha256
    import pytest
    from evaluation.sec_parser.corpus import (
        Filing,
        verified_archive_bytes,
    )

    tag = b'<script type="text/javascript" src="/old"></script>'
    raw = b"<body>Quarterly results." + tag + b"</body>"
    case = Filing(
        cik="0000320193",
        accession="0000320193-19-000066",
        document="report.htm",
        sha256=sha256(raw).hexdigest(),
        issuer="Apple",
        form="10-Q",
        split="incident",
    )
    delivered = raw.replace(b"/old", b"/new")
    assert verified_archive_bytes(delivered, case, [tag]) == raw
    with pytest.raises(ValueError, match="checksum mismatch"):
        verified_archive_bytes(delivered.replace(b"results", b"changes"), case, [tag])


def test_final_holdout_is_disjoint_and_excluded_from_default_scoring():
    from collections import Counter
    from evaluation.sec_parser.corpus import (
        load_corpus,
        load_final_holdout,
    )

    development, _ = load_corpus()
    final, _ = load_final_holdout()

    assert {case.cik for case in final}.isdisjoint(case.cik for case in development)
    assert len({case.cik for case in final}) == 30
    assert Counter(case.form for case in final) == {"8-K": 30, "10-K": 30, "10-Q": 30}
    assert {case.split for case in final} == {"final"}
    assert all(case.split != "final" for case in development)
    assert all(case.expected for case in final)
    assert {
        (case.form, case.asset_band)
        for case in final
        if case.sections or case.sampled_passages
    } == {
        (form, band)
        for form in ("8-K", "10-K", "10-Q")
        for band in ("small", "mid", "large")
    }


def test_final_measurement_replays_synthetic_filing_and_only_writes_aggregates(
    tmp_path, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from hashlib import sha256
    import json
    import sys
    from evaluation.sec_parser import corpus, run
    from evaluation.sec_parser.corpus import Filing

    html = (
        b"<h2>Item 1. Business</h2><p>We sell equipment.</p>"
        b"<h2>Item 1A. Risk Factors</h2><p>Demand varies seasonally.</p>"
    )
    case = Filing(
        issuer="Example",
        cik="0000000001",
        accession="0000000001-25-000001",
        document="results.htm",
        sha256=sha256(html).hexdigest(),
        form="10-K",
        split="final",
        asset_band="small",
        index_paths=["item_1", "item_1a"],
        sampled_passages={"item_1a": ["Demand varies seasonally."]},
    )
    (tmp_path / f"{case.accession}.htm").write_bytes(html)
    output = tmp_path / "result.json"
    monkeypatch.setattr(corpus, "load_final_holdout", lambda: ([case], "test-corpus"))
    monkeypatch.setattr(run, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(
        sys,
        "argv",
        ["eval", "--final-holdout", "--cache", str(tmp_path), "--output", str(output)],
    )

    assert run.main() == 0
    report = json.loads(output.read_text())
    assert report["summary"]["all"]["exact_outlines"] == 1
    assert report["summary"]["all"]["placed_probes"] == 1
    assert report["summary"]["small"]["filings"] == 1
    assert "filings" not in report and "findings" not in report
    assert case.accession not in output.read_text()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_checkpoint_stores_failed_and_completed_runs_separately(get_session):
    import pytest
    from evaluation.sec_parser.runs import record_run
    from database.documents.parser_evaluations import ParserEvaluationRun

    def measure(cohort):
        return cohort_report({"filings": 2 if cohort == "training" else 1})

    identity = {"revision": "a" * 40, "dirty": True}

    def exercise(db):

        def interrupted(cohort):
            if cohort == "test":
                raise ValueError("missing filing")
            return measure(cohort)

        with pytest.raises(ValueError, match="missing filing"):
            record_run(db, identity, "first try", interrupted)
        complete = record_run(db, identity, "second try", measure)
        db.expire_all()
        runs = db.query(ParserEvaluationRun).order_by(ParserEvaluationRun.change).all()
        assert [r.status for r in runs] == ["failed", "completed"]
        assert runs[0].training == measure("training").to_json()
        assert runs[0].test is None
        assert runs[1].id == complete.id and runs[1].test == measure("test").to_json()
        assert all(r.finished_at and r.identity == identity for r in runs)

    await get_session.run_sync(exercise)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_failed_training_write_keeps_the_original_error_and_a_failed_run(
    get_session, monkeypatch
):
    from sqlalchemy import select
    from sqlalchemy.exc import OperationalError
    from evaluation.sec_parser.runs import record_run
    from database.documents.parser_evaluations import ParserEvaluationRun

    def exercise(db):
        commit, commits = db.commit, []

        def lose_connection_writing_training():
            commits.append(None)
            if len(commits) == 2:
                raise OperationalError("UPDATE", {}, Exception("connection lost"))
            commit()

        monkeypatch.setattr(db, "commit", lose_connection_writing_training)
        with pytest.raises(OperationalError, match="connection lost"):
            record_run(
                db, {"revision": "test"}, "Lost write", lambda _: cohort_report()
            )
        row = db.scalars(select(ParserEvaluationRun)).one()
        assert row.status == "failed" and row.training is None
        assert row.finished_at and "connection lost" in row.error

    await get_session.run_sync(exercise)


def live_identity() -> dict:
    from evaluation.sec_parser import corpus

    corpora = {
        "training": corpus.load_corpus()[1],
        "test": corpus.load_final_holdout()[1],
    }
    return provenance.measurement_identity("b" * 40, False, POLICY, corpora)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_parser_edit_during_training_cannot_publish_a_complete_checkpoint(
    get_session, monkeypatch
):
    from sqlalchemy import select
    from evaluation.sec_parser import checkpoint
    from database.documents.parser_evaluations import ParserEvaluationRun

    live = SimpleNamespace(
        identity=live_identity(), training=cohort_report(findings={}).to_json()
    )
    monkeypatch.setattr(checkpoint, "live_run", lambda db, workers: live)
    fingerprints = iter(("original", "edited"))
    monkeypatch.setattr(checkpoint, "working_tree_state", lambda: next(fingerprints))
    monkeypatch.setattr(
        checkpoint.run, "measure", lambda *args, **kwargs: cohort_report(findings={})
    )

    def exercise(db):
        with pytest.raises(ValueError, match="Candidate changed"):
            checkpoint.checkpoint(db, "Dirty checkout", "v27", 1, False)
        row = db.scalars(select(ParserEvaluationRun)).one()
        assert row.status == "failed" and row.test is None

    await get_session.run_sync(exercise)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_checkpoint_gains_a_finding_against_live_and_links_both_runs(
    get_session, monkeypatch
):
    """The verdict is a Postgres link between two recorded runs."""
    from sqlalchemy import select
    from evaluation.sec_parser import checkpoint
    from database.documents.parser_evaluations import (
        ParserEvaluationComparison,
        ParserEvaluationRun,
    )

    def measured(found):
        return cohort_report(findings={"0000000001-25-000001": found})

    monkeypatch.setattr(checkpoint, "working_tree_state", lambda: "unchanged")
    monkeypatch.setattr(
        checkpoint.run, "measure", lambda *args, **kwargs: measured(["wrong_order"])
    )

    def exercise(db):
        live = ParserEvaluationRun(
            change="Evaluate committed parser main",
            identity=live_identity(),
            identity_digest="live",
            status="completed",
            training=measured([]).to_json(),
        )
        db.add(live)
        db.commit()
        monkeypatch.setattr(checkpoint, "live_run", lambda db, workers: live)

        row = checkpoint.checkpoint(db, "Reorder Items", "v27", 1, False)

        link = db.scalars(select(ParserEvaluationComparison)).one()
        assert row.training["comparison"] == {
            "0000000001-25-000001": {"new": ["wrong_order"], "resolved": []}
        }
        assert (link.candidate_id, link.baseline_id) == (row.id, live.id)
        assert (link.target, link.baseline_revision) == ("origin/main", "b" * 40)
        assert link.verdict == "regression"

    await get_session.run_sync(exercise)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_holdout_execution_errors_remain_readable_without_a_reusable_score(
    get_session,
):
    from sqlalchemy import select
    from evaluation.sec_parser.runs import record_run
    from database.documents.parser_evaluations import ParserEvaluationRun

    def measure(cohort):
        return cohort_report({"execution_errors": int(cohort == "test")})

    def exercise(db):
        with pytest.raises(ValueError, match="execution errors"):
            record_run(db, {"revision": "test"}, "Test incomplete holdout", measure)
        row = db.scalars(select(ParserEvaluationRun)).one()
        assert row.status == "failed" and row.test == measure("test").to_json()

    await get_session.run_sync(exercise)
