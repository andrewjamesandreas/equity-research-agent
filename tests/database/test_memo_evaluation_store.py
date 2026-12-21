"""Characterize durable memo evaluation writes and the offline records commands.

Every store method opens and commits its own sessions, so these tests read the
outcome through independent connections to a committed private schema. No test
contacts a model or the network: reports and gateway records are synthetic.
"""

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.contract_types import canonical_json
from app.services.research_jobs.research_memo.request import SecProjection
from app.services.research_jobs.research_memo.runs import SavedResearchMemoRun
from database.documents.memo_evaluations import (
    MemoEvaluationAttempt,
    MemoEvaluationReview,
)
from evaluation.common.output import write_evaluation_json
from evaluation.research_memo import evaluate, run
from evaluation.research_memo.evaluation_store import EvaluationStore
from evaluation.research_memo.inputs import EvaluationTarget, load_evaluation_inputs
from evaluation.research_memo.records import GatewayRecord, ReviewRecord
from evaluation.research_memo.report import (
    Measurement,
    MemoEvaluationReport,
    Preflight,
    RequestMeasurement,
)

import financial_memo_fixtures as memo_fixtures
from storage_fakes import InMemoryObjectStorage

pytestmark = [pytest.mark.parametrize("get_session", ["committed"], indirect=True)]

selected = memo_fixtures.selected
completed_batch = memo_fixtures.completed_batch
set_repository = memo_fixtures.set_repository
valid_research_job_id = memo_fixtures.valid_research_job_id
publications = memo_fixtures.publications
financial_run = memo_fixtures.financial_run
research_job_workflow_version = memo_fixtures.research_job_workflow_version
assessment_configuration = memo_fixtures.assessment_configuration

WIRE = b'{"input":"exact request"}'
REPORT_MTIME = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
REVIEW = {
    "method": "manual",
    "scope": "draft",
    "rubric_version": "memo-rubric/v1",
    "reviewer": {"provenance": "human"},
    "scores": {"citations": {"numerator": 3, "denominator": 4}},
}


@dataclass(frozen=True)
class SavedSource:
    """A committed memo run read back as the evaluation command reads it."""

    research_job_id: UUID
    user_id: UUID
    saved: SavedResearchMemoRun
    sec: SecProjection
    sessions: async_sessionmaker[AsyncSession]

    @property
    def run_id(self) -> UUID:
        return self.saved.id


@pytest.fixture
async def source(financial_run) -> SavedSource:
    """Load the owned run and its SEC projection through the command's own reader."""
    scope, _, sessions, claimed = financial_run
    saved, sec = await load_evaluation_inputs(
        EvaluationTarget(scope["research_job_id"], scope["user_id"], claimed.run.id),
        sessions,
    )
    return SavedSource(scope["research_job_id"], scope["user_id"], saved, sec, sessions)


@pytest.fixture
def storage() -> InMemoryObjectStorage:
    return InMemoryObjectStorage({})


@pytest.fixture
def store(source: SavedSource, storage: InMemoryObjectStorage) -> EvaluationStore:
    return EvaluationStore(source.sessions, storage)


def preflight(source: SavedSource, wire: bytes = WIRE) -> Preflight:
    """Return the preflight fields that bind a request to its saved input."""
    return Preflight(
        run_id=source.run_id,
        input_digest=source.saved.input_digest,
        config_digest=source.saved.configuration.content_digest,
        request=RequestMeasurement(
            bytes=len(wire),
            estimated_tokens=len(wire) // 4,
            sha256=sha256(wire).hexdigest(),
            components={"prompt": Measurement(bytes=len(wire), estimated_tokens=1)},
            model="test-model",
        ),
    )


def cited_draft(source: SavedSource) -> dict:
    """Cite one labelled passage, one financial fact and one unknown passage."""
    label = next(iter(source.sec.passage_id_by_label))
    financial = next(iter(source.saved.inputs.allowed_financial_evidence))
    return {
        "research_memo": (
            f"Revenue grew. [[passage:{label}]] [[financial:{financial}]] "
            "[[passage:unknown]]"
        ),
    }


def terminal_report(
    source: SavedSource,
    attempt: UUID,
    *,
    status: str = "accepted",
    draft: dict | None = None,
) -> dict:
    """Build the JSON report the detached writer saves after one dispatch."""
    return {
        "attempt_id": str(attempt),
        "run_id": str(source.run_id),
        "research_job_id": str(source.research_job_id),
        "status": status,
        "preflight": preflight(source).as_json(),
        "raw_draft": draft,
        "known_usage": {"requests": 1},
        "provider_response_id": "resp-test",
    }


def gateway_record(attempt: UUID, **changes: object) -> GatewayRecord:
    return GatewayRecord.model_validate(
        {
            "request_id": "resp-test",
            "call_id": str(attempt),
            "status": "success",
            "started": "2026-03-04T05:06:00Z",
            "ended": "2026-03-04T05:06:07Z",
            "model": "test-model",
            "spend_usd": 0.12,
        }
        | changes
    )


async def read_attempt(source: SavedSource, attempt: UUID) -> MemoEvaluationAttempt:
    async with source.sessions() as session:
        return await session.get_one(MemoEvaluationAttempt, attempt)


async def read_reviews(
    source: SavedSource, attempt: UUID
) -> list[MemoEvaluationReview]:
    async with source.sessions() as session:
        return list(
            await session.scalars(
                select(MemoEvaluationReview).where(
                    MemoEvaluationReview.attempt_id == attempt
                )
            )
        )


async def finished_attempt(store: EvaluationStore, source: SavedSource) -> UUID:
    """Reserve, checkpoint and accept one attempt with a cited draft."""
    attempt = uuid4()
    await store.reserve(attempt, source.run_id, started_at=None, revision="rev-a")
    await store.checkpoint(attempt, source.run_id, WIRE, preflight(source), source.sec)
    report = terminal_report(source, attempt, draft=cited_draft(source))
    await store.finish(
        attempt,
        source.run_id,
        MemoEvaluationReport.model_validate(report),
        source.sec,
        source.saved,
        finished_at=None,
    )
    return attempt


async def test_reserve_grants_dispatch_once_and_rejects_changed_links_or_commit(
    store: EvaluationStore, source: SavedSource
) -> None:
    attempt, started = uuid4(), datetime(2026, 3, 4, tzinfo=UTC)

    created = await store.reserve(
        attempt, source.run_id, started_at=started, revision=None
    )
    replayed = await store.reserve(
        attempt, source.run_id, started_at=None, revision="rev-a"
    )
    replayed_without_commit = await store.reserve(
        attempt, source.run_id, started_at=None, revision=None
    )

    assert (created, replayed, replayed_without_commit) == (True, False, False)
    row = await read_attempt(source, attempt)
    assert (row.status, row.started_at, row.source_run_id) == (
        "started",
        started,
        source.run_id,
    )
    assert row.configuration == {"evaluator_commit": "rev-a"}
    with pytest.raises(ValueError, match="different evaluator commit"):
        await store.reserve(attempt, source.run_id, started_at=None, revision="rev-b")
    with pytest.raises(ValueError, match="different source or comparison links"):
        await store.reserve(
            attempt, source.run_id, started_at=None, revision=None, retry_of=attempt
        )


async def test_checkpoint_retains_request_once_and_rejects_another_without_storing_it(
    store: EvaluationStore, source: SavedSource, storage: InMemoryObjectStorage
) -> None:
    attempt = uuid4()
    await store.reserve(attempt, source.run_id, started_at=None, revision="rev-a")
    digest = sha256(WIRE).hexdigest()
    key = f"evals/memo-writer/{source.run_id}/{digest}"

    await store.checkpoint(attempt, source.run_id, WIRE, preflight(source), source.sec)
    await store.checkpoint(attempt, source.run_id, WIRE, preflight(source), source.sec)

    row = await read_attempt(source, attempt)
    assert row.artifacts == {
        "request": {"key": key, "uri": f"memory://{key}", "sha256": digest}
    }
    assert row.configuration == {
        "evaluator_commit": "rev-a",
        **preflight(source).as_json(),
    }
    assert row.aliases == {
        label: str(uid) for label, uid in source.sec.passage_id_by_label.items()
    }
    assert storage.objects[key] == WIRE
    other = b'{"input":"another request"}'
    with pytest.raises(ValueError, match="Invalid evaluation checkpoint"):
        await store.checkpoint(
            attempt, source.run_id, other, preflight(source, other), source.sec
        )
    with pytest.raises(ValueError, match="Request digest differs from preflight"):
        await store.checkpoint(
            attempt, source.run_id, other, preflight(source), source.sec
        )
    assert set(storage.objects) == {key}


async def test_finish_records_result_and_citations_once_and_rejects_another_result(
    store: EvaluationStore, source: SavedSource
) -> None:
    attempt = uuid4()
    await store.reserve(attempt, source.run_id, started_at=None, revision="rev-a")
    await store.checkpoint(attempt, source.run_id, WIRE, preflight(source), source.sec)
    draft = cited_draft(source)
    report = terminal_report(source, attempt, draft=draft)

    for finished_at in (REPORT_MTIME, datetime(2027, 1, 1, tzinfo=UTC)):
        await store.finish(
            attempt,
            source.run_id,
            MemoEvaluationReport.model_validate(report),
            source.sec,
            source.saved,
            finished_at=finished_at,
        )

    row = await read_attempt(source, attempt)
    assert (row.status, row.finished_at) == ("accepted", REPORT_MTIME)
    assert row.draft_digest == sha256(canonical_json(draft)).hexdigest()
    assert set(row.artifacts) == {"request", "report", "draft"}
    assert (
        row.artifacts["report"]["sha256"] == sha256(canonical_json(report)).hexdigest()
    )
    passage = next(iter(source.sec.passage_id_by_label.values()))
    financial = next(iter(source.saved.inputs.allowed_financial_evidence))
    assert [(c["kind"], c["resolved_id"]) for c in row.citations] == [
        ("passage", str(passage)),
        ("financial", str(financial)),
        ("passage", None),
    ]
    assert row.result["reference_counts"] == {
        "passage": {"valid": 1, "distinct": 2},
        "financial": {"valid": 1, "distinct": 1},
    }
    assert row.result["provider_response_id"] == "resp-test"
    with pytest.raises(ValueError, match="Terminal result differs"):
        await store.finish(
            attempt,
            source.run_id,
            MemoEvaluationReport.model_validate(
                terminal_report(source, attempt, status="failed")
            ),
            source.sec,
            source.saved,
            finished_at=None,
        )


async def test_review_appends_bound_review_once_and_rejects_reused_review_id(
    store: EvaluationStore, source: SavedSource
) -> None:
    attempt = await finished_attempt(store, source)
    digest = (await read_attempt(source, attempt)).draft_digest
    review_id, record = uuid4(), ReviewRecord.model_validate(REVIEW)

    await store.review(review_id, attempt, digest, record)
    await store.review(review_id, attempt, digest, record)

    reviews = await read_reviews(source, attempt)
    assert [(r.id, r.draft_digest, r.review) for r in reviews] == [
        (review_id, digest, record.model_dump(mode="json"))
    ]
    regraded = ReviewRecord.model_validate(
        REVIEW | {"scores": {"citations": {"numerator": 4, "denominator": 4}}}
    )
    with pytest.raises(ValueError, match="already belongs to a different review"):
        await store.review(review_id, attempt, digest, regraded)


async def test_review_of_another_draft_raises_value_error_and_records_nothing(
    store: EvaluationStore, source: SavedSource
) -> None:
    attempt = await finished_attempt(store, source)

    with pytest.raises(ValueError, match="draft digest differs"):
        await store.review(
            uuid4(), attempt, "0" * 64, ReviewRecord.model_validate(REVIEW)
        )

    assert await read_reviews(source, attempt) == []


async def test_reconcile_merges_gateway_observation_and_rejects_conflicting_one(
    store: EvaluationStore, source: SavedSource
) -> None:
    attempt = await finished_attempt(store, source)
    observation = gateway_record(attempt)

    await store.reconcile(attempt, observation)
    await store.reconcile(attempt, observation)

    row = await read_attempt(source, attempt)
    assert row.gateway == observation.model_dump(mode="json", exclude_none=True)
    with pytest.raises(ValueError, match="conflicts with an existing observation"):
        await store.reconcile(attempt, gateway_record(attempt, spend_usd=0.5))
    with pytest.raises(ValueError, match="response identity mismatch"):
        await store.reconcile(attempt, gateway_record(attempt, request_id="other"))


async def test_reconcile_requires_linkage_evidence_for_an_unanswered_attempt(
    store: EvaluationStore, source: SavedSource
) -> None:
    attempt = uuid4()
    await store.reserve(attempt, source.run_id, started_at=None, revision="rev-a")
    unlinked = gateway_record(attempt, call_id=None)

    with pytest.raises(ValueError, match="linkage evidence"):
        await store.reconcile(attempt, unlinked)
    with pytest.raises(ValueError, match="call identity mismatch"):
        await store.reconcile(attempt, gateway_record(attempt, call_id=str(uuid4())))
    await store.reconcile(
        attempt, gateway_record(attempt, call_id=None, linkage_evidence="log row 7")
    )

    row = await read_attempt(source, attempt)
    assert row.gateway["linkage_evidence"] == "log row 7"


async def recover(
    store: EvaluationStore, source: SavedSource, attempt: UUID, path: Path
) -> None:
    """Run the recover command's action against the test schema and storage."""
    await evaluate.recover_live_trial(
        attempt, source.user_id, path, sessions=source.sessions, store=store
    )


def write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload))
    return path


async def test_review_command_retains_ledger_and_rejects_a_regraded_review_id(
    store: EvaluationStore,
    source: SavedSource,
    storage: InMemoryObjectStorage,
    tmp_path: Path,
) -> None:
    attempt = await finished_attempt(store, source)
    digest = (await read_attempt(source, attempt)).draft_digest
    ledger = tmp_path / "ledger.txt"
    ledger.write_bytes(b"private grading notes")
    review_id = uuid4()
    review_file = write_json(tmp_path / "review.json", REVIEW)

    await run.record_review(store, attempt, review_id, digest, review_file, ledger)
    await run.record_review(store, attempt, review_id, digest, review_file, ledger)

    [review] = await read_reviews(source, attempt)
    ledger_ref = review.review["artifacts"]["ledger"]
    assert storage.objects[ledger_ref["key"]] == b"private grading notes"
    assert ledger_ref["sha256"] == sha256(b"private grading notes").hexdigest()
    ledger.write_bytes(b"edited grading notes")
    with pytest.raises(ValueError, match="already belongs to a different review"):
        await run.record_review(store, attempt, review_id, digest, review_file, ledger)


async def test_gateway_command_attaches_spend_log_and_rejects_a_conflicting_log(
    store: EvaluationStore, source: SavedSource, tmp_path: Path
) -> None:
    attempt = await finished_attempt(store, source)
    payload = gateway_record(attempt).model_dump(mode="json")
    spend_log = write_json(tmp_path / "spend.json", payload)

    await run.record_gateway(store, attempt, spend_log)
    await run.record_gateway(store, attempt, spend_log)

    row = await read_attempt(source, attempt)
    assert row.gateway["spend_usd"] == 0.12
    write_json(spend_log, payload | {"spend_usd": 0.5})
    with pytest.raises(ValueError, match="conflicts with an existing observation"):
        await run.record_gateway(store, attempt, spend_log)


async def test_recover_command_finishes_from_report_with_file_mtime_once(
    store: EvaluationStore, source: SavedSource, tmp_path: Path
) -> None:
    attempt = uuid4()
    await store.reserve(attempt, source.run_id, started_at=None, revision="rev-a")
    report = terminal_report(source, attempt, draft=cited_draft(source))
    path = write_json(tmp_path / "report.json", report)
    os.utime(path, (REPORT_MTIME.timestamp(), REPORT_MTIME.timestamp()))

    await recover(store, source, attempt, path)
    os.utime(path, (0, 0))
    await recover(store, source, attempt, path)

    row = await read_attempt(source, attempt)
    assert (row.status, row.finished_at) == ("accepted", REPORT_MTIME)
    assert (
        row.artifacts["report"]["sha256"] == sha256(canonical_json(report)).hexdigest()
    )
    write_json(path, report | {"status": "failed"})
    with pytest.raises(ValueError, match="Terminal result differs"):
        await recover(store, source, attempt, path)


async def test_recover_command_loads_a_full_saved_report_and_keeps_its_bytes(
    store: EvaluationStore, source: SavedSource, tmp_path: Path
) -> None:
    """Recover a report in the exact shape the live command saved before typing."""
    attempt = uuid4()
    await store.reserve(attempt, source.run_id, started_at=None, revision="rev-a")
    passage = next(iter(source.sec.passage_id_by_label.values()))
    configuration = source.saved.configuration
    report = {
        "status": "accepted",
        "failure": None,
        "preflight": {
            "run_id": str(source.run_id),
            "input_digest": source.saved.input_digest,
            "config_digest": configuration.content_digest,
            "provider_route": configuration.provider_route,
            "reasoning": configuration.model_settings.openai_reasoning_effort,
            "prompt_version": configuration.prompt_version,
            "limits": configuration.execution_limits.model_dump(mode="json"),
            "tokenizer": configuration.execution_limits.input_tokenizer,
            "schema_version": configuration.schema_version,
            "validator_version": configuration.validator_version,
            "request": {
                "bytes": 2048,
                "estimated_tokens": 512,
                "sha256": sha256(WIRE).hexdigest(),
                "components": {
                    "instructions": {"bytes": 400, "estimated_tokens": 100},
                    "prompt": {"bytes": 48, "estimated_tokens": 12},
                    "assessment_input": {"bytes": 1200, "estimated_tokens": 300},
                    "output_schema": {"bytes": 400, "estimated_tokens": 100},
                },
                "model": "test-model",
            },
            "reasoning_on_wire": "medium",
        },
        "known_usage": {"input_tokens": 100, "output_tokens": 20, "requests": 1},
        "gateway_call_id": str(attempt),
        "raw_draft": cited_draft(source),
        "resolved_draft": {"research_memo": f"Revenue grew. [[passage:{passage}]]"},
        "provider_response_id": "resp-test",
        "provider_model": "test-model",
        "reasoning_tokens": 0,
        "gateway_http_status": 200,
        "gateway_reported_cost_usd": "0.0123",
        "gateway_deployment_id": "deployment-1",
        "citation_review": {
            "cited_passages": [str(passage)],
            "cited_financial_evidence": [],
            "semantic_review": "pending",
        },
        "elapsed_seconds": 12.3456789,
        "attempt_id": str(attempt),
        "run_id": str(source.run_id),
        "research_job_id": str(source.research_job_id),
        "live": True,
    }
    path = tmp_path / "report.json"
    write_evaluation_json(path, report)

    await recover(store, source, attempt, path)

    row = await read_attempt(source, attempt)
    assert row.status == "accepted"
    assert (
        row.artifacts["report"]["sha256"] == sha256(canonical_json(report)).hexdigest()
    )
    assert row.configuration == {"evaluator_commit": "rev-a", **report["preflight"]}
    assert row.result["known_usage"] == report["known_usage"]
    assert row.result["gateway_reported_cost_usd"] == "0.0123"
    assert row.result["elapsed_seconds"] == 12.3456789
