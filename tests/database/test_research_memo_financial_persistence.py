"""Versioned selected financial memo publication and owned recovery."""

import asyncio
import copy
import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, text, update
from sqlalchemy.exc import IntegrityError

from app.domain.financial_analysis_sets import content_digest
from app.services.research_jobs.reports import read_published_memo_citation
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.inputs import (
    assemble_financial_memo_input,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_filings_only_configuration,
)
from app.services.research_jobs.research_memo.runs import (
    ActiveMemoClaim,
    EligibleMemoWork,
    MemoPublication,
    ResearchMemoFailure,
    SavedMemoSuccess,
)
from database.crud.claims import ClaimLostError, ResearchJobInactiveError
from database.research_jobs.models import ResearchJob
from database.research_memo.models import ResearchMemoRun

import financial_memo_fixtures as memo_fixtures
from claim_helpers import expire_memo_claim, memo_attempts

selected = memo_fixtures.selected
completed_batch = memo_fixtures.completed_batch
set_repository = memo_fixtures.set_repository
valid_research_job_id = memo_fixtures.valid_research_job_id
publications = memo_fixtures.publications
financial_run = memo_fixtures.financial_run
research_job_workflow_version = memo_fixtures.research_job_workflow_version
assessment_configuration = memo_fixtures.assessment_configuration
configuration = memo_fixtures.configuration
repository = memo_fixtures.repository
memo = memo_fixtures.memo

pytestmark = [
    pytest.mark.parametrize("get_session", ["committed"], indirect=True),
]


async def assert_guard_rejects(session, statement):
    """Expect a database guard to reject one write inside its own savepoint."""
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(statement)


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
@pytest.mark.parametrize("published_input", ["full"], indirect=True)
async def test_financial_publication_recovers_original_pins_and_authoritative_citations(
    publications,
):
    scope, _, financial, sessions = publications
    async with sessions() as session, session.begin():
        store = repository(session, sessions)
        claimed = await store.ensure_and_claim_run(
            **scope, configuration_factory=configuration
        )
    original = claimed.run.inputs
    passage_id = next(iter(original.allowed_passages))
    financial_id = next(
        item.id for item in financial.references if item.kind == "quote"
    )
    output = ResearchMemoOutput(
        research_memo=f"Reported facts [[passage:{passage_id}]]; price [[financial:{financial_id}]].",
        assumptions=(),
        ranked_research_backlog=(),
    )
    fabricated = original.allowed_passages[passage_id].model_dump(mode="json")
    fabricated["source"]["source_url"] = "https://example.com/fabricated"
    async with sessions() as session, session.begin():
        await assert_guard_rejects(
            session,
            update(ResearchMemoRun)
            .where(ResearchMemoRun.id == claimed.run.id)
            .values(
                status="completed",
                completed_at=datetime.now(timezone.utc),
                output_snapshot=output.model_dump(mode="json"),
                cited_passages=[fabricated],
            ),
        )
        saved = await repository(session, sessions).publish(
            scope["research_job_id"],
            scope["user_id"],
            claimed.run.id,
            publication=MemoPublication.for_run(claimed.run, output),
            claim_token=claimed.claim.token,
        )
    async with sessions() as session:
        recovered = await repository(session, sessions).get_for_research_job(
            scope["research_job_id"], scope["user_id"]
        )
        visible = await read_published_memo_citation(
            session, scope["research_job_id"], scope["user_id"], passage_id
        )
        hidden = await read_published_memo_citation(
            session, scope["research_job_id"], uuid4(), passage_id
        )
    assert recovered == saved
    assert recovered.inputs == original
    assert recovered.configuration == configuration()
    assert recovered.input_digest == original.content_digest
    assert recovered.cited_financial_evidence == (
        financial.resolve_evidence(financial_id),
    )
    assert recovered.cited_financial_evidence[0].observation.market_price == 123
    assert recovered.cited_passages == (original.allowed_passages[passage_id],)
    assert visible == original.allowed_passages[passage_id]
    assert hidden is None


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize("selected", [{}], indirect=True)
async def test_memo_run_guards_reject_changed_pins_and_forged_or_completed_content(
    financial_run, get_session, other_research_job_id, subtests
):
    """Guards hold before publication, which cites every kind in first-appearance order."""
    scope, financial, sessions, claimed = financial_run
    await get_session.commit()
    run_id = claimed.run.id
    async with sessions() as session:
        row = await session.get(ResearchMemoRun, run_id)
        copied_run = {
            "research_job_id": row.research_job_id,
            "assessment_set_id": row.assessment_set_id,
            "financial_analysis_set_id": row.financial_analysis_set_id,
            "input_digest": row.input_digest,
            "input_snapshot": row.input_snapshot,
            "configuration_digest": row.configuration_digest,
            "configuration_snapshot": row.configuration_snapshot,
        }
    pending_guards = {
        "pin_mutation": update(ResearchMemoRun)
        .where(ResearchMemoRun.id == run_id)
        .values(input_digest="f" * 64),
        "duplicate_selection": insert(ResearchMemoRun).values(id=uuid4(), **copied_run),
        "cross_job_set": insert(ResearchMemoRun).values(
            id=uuid4(), **{**copied_run, "research_job_id": other_research_job_id}
        ),
    }
    ids = {
        kind: next(item.id for item in financial.references if item.kind == kind)
        for kind in ("statement", "quote", "ttm", "calculation", "peer_metric")
    }
    for kind, evidence_id in ids.items():
        forged = financial.resolve_evidence(evidence_id).model_dump(mode="json")
        forged["sources"]["payloads"][0]["provider"] = "forged-provider"
        pending_guards[f"forged_{kind}_citation"] = (
            update(ResearchMemoRun)
            .where(ResearchMemoRun.id == run_id)
            .values(
                status="completed",
                output_snapshot=memo(f"[[financial:{evidence_id}]]").model_dump(
                    mode="json"
                ),
                cited_financial_evidence=[forged],
                completed_at=datetime.now(timezone.utc),
            )
        )
    async with sessions() as session, session.begin():
        for name, statement in pending_guards.items():
            with subtests.test(guard=name):
                await assert_guard_rejects(session, statement)

    ordered = list(ids.values())
    output = memo(" ".join(f"[[financial:{item}]]" for item in (*ordered, ordered[0])))
    async with sessions() as session, session.begin():
        saved = await repository(session, sessions).publish(
            scope["research_job_id"],
            scope["user_id"],
            run_id,
            publication=MemoPublication.for_run(claimed.run, output),
            claim_token=claimed.claim.token,
        )
    assert [item.id for item in saved.cited_financial_evidence] == ordered
    assert saved.cited_financial_evidence[3].observation.formula_id
    assert saved.cited_financial_evidence[4].observation.peers

    completed_guards = {
        "output_replacement": update(ResearchMemoRun)
        .where(ResearchMemoRun.id == run_id)
        .values(output_snapshot={"research_memo": "Replacement"}),
        "deletion": delete(ResearchMemoRun).where(ResearchMemoRun.id == run_id),
    }
    async with sessions() as session, session.begin():
        for name, statement in completed_guards.items():
            with subtests.test(guard=name):
                await assert_guard_rejects(session, statement)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_financial_publication_rejects_foreign_reference(financial_run):
    scope, _, sessions, claimed = financial_run
    async with sessions() as session, session.begin():
        with pytest.raises(ValueError):
            await repository(session, sessions).publish(
                scope["research_job_id"],
                scope["user_id"],
                claimed.run.id,
                publication=MemoPublication.for_run(
                    claimed.run, memo(f"[[financial:{uuid4()}]]")
                ),
                claim_token=claimed.claim.token,
            )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_financial_success_reuses_identity_and_rejects_conflict_or_foreign_access(
    financial_run,
):
    scope, _, sessions, claimed = financial_run
    job_id, user_id, run_id = scope["research_job_id"], scope["user_id"], claimed.run.id
    async with sessions() as session, session.begin():
        store = repository(session, sessions)
        with pytest.raises(PermissionError):
            await store.publish(
                uuid4(),
                user_id,
                run_id,
                publication=MemoPublication.for_run(claimed.run, memo()),
                claim_token=claimed.claim.token,
            )
        with pytest.raises(ValueError, match="belong"):
            await store.publish(
                job_id,
                user_id,
                uuid4(),
                publication=MemoPublication.for_run(claimed.run, memo()),
                claim_token=claimed.claim.token,
            )
        saved = await store.publish(
            job_id,
            user_id,
            run_id,
            publication=MemoPublication.for_run(claimed.run, memo()),
            claim_token=claimed.claim.token,
        )
    async with sessions() as session, session.begin():
        await session.execute(
            update(ResearchJob)
            .where(ResearchJob.id == job_id)
            .values(status="completed")
        )
    async with sessions() as session, session.begin():
        store = repository(session, sessions)
        assert await store.get_for_research_job(job_id, user_id) == saved
        assert (
            await store.publish(
                job_id,
                user_id,
                run_id,
                publication=MemoPublication.for_run(claimed.run, memo()),
                claim_token=claimed.claim.token,
            )
            == saved
        )
        with pytest.raises(ValueError, match="Conflicting"):
            await store.publish(
                job_id,
                user_id,
                run_id,
                publication=MemoPublication.for_run(claimed.run, memo("Changed.")),
                claim_token=claimed.claim.token,
            )
        with pytest.raises(PermissionError):
            await store.get_for_research_job(job_id, uuid4())


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_parallel_memo_claims_grant_exactly_one_writer(publications):
    scope, _, _, sessions = publications
    async with sessions() as session, session.begin():
        run = await repository(session, sessions).ensure_run(
            **scope, configuration_factory=configuration
        )

    async def claim():
        async with sessions() as session, session.begin():
            return await repository(session, sessions).ensure_and_claim_run(
                **scope, configuration_factory=configuration
            )

    results = await asyncio.gather(claim(), claim())
    winner = next(item for item in results if isinstance(item, EligibleMemoWork))
    blocked = next(item for item in results if isinstance(item, ActiveMemoClaim))
    assert winner.run.id == blocked.run.id == run.id
    assert winner.claim.token == blocked.claim.token
    assert (winner.claim.expires_at - winner.claim.started_at).total_seconds() == (
        configuration().execution_limits.timeout_seconds + 30
    )
    async with sessions() as session:
        attempts = await memo_attempts(session, run.id)
    assert [(item.id, item.status) for item in attempts] == [
        (winner.claim.attempt_id, "running")
    ]


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_expired_and_cancelled_attempts_keep_original_pins_and_fence_stale_workers(
    financial_run,
):
    scope, _, sessions, first = financial_run
    job_id, user_id, run_id = scope["research_job_id"], scope["user_id"], first.run.id
    await expire_memo_claim(sessions, run_id)
    cancelled = ResearchMemoFailure(
        failure_type="cancelled",
        error_type="CancelledError",
        message="Writer was cancelled.",
        occurred_at=datetime.now(timezone.utc),
    )

    async def write(operation, token):
        async with sessions() as session, session.begin():
            store = repository(session, sessions)
            if operation == "publish":
                return await store.publish(
                    job_id,
                    user_id,
                    run_id,
                    publication=MemoPublication.for_run(first.run, memo()),
                    claim_token=token,
                )
            return await store.record_failure(
                job_id, user_id, run_id, failure=cancelled, claim_token=token
            )

    with pytest.raises(ClaimLostError):
        await write("publish", first.claim.token)
    async with sessions() as session, session.begin():
        second = await repository(session, sessions).ensure_and_claim_run(
            **scope,
            configuration_factory=lambda: pytest.fail("Recovery read current defaults"),
        )
    assert second.run.inputs == first.run.inputs
    assert second.run.configuration == first.run.configuration
    assert second.claim.token != first.claim.token
    await write("record_failure", second.claim.token)
    async with sessions() as session, session.begin():
        third = await repository(session, sessions).ensure_and_claim_run(
            **scope, configuration_factory=configuration
        )
    assert isinstance(third, EligibleMemoWork)
    assert third.run.inputs == first.run.inputs
    for token in (first.claim.token, second.claim.token):
        for operation in ("publish", "record_failure"):
            with pytest.raises(ClaimLostError):
                await write(operation, token)
    saved = await write("publish", third.claim.token)
    async with sessions() as session, session.begin():
        reused = await repository(session, sessions).ensure_and_claim_run(
            **scope, configuration_factory=configuration
        )
        attempts = await memo_attempts(session, run_id)
    assert isinstance(reused, SavedMemoSuccess)
    assert reused.run == saved
    assert [(item.id, item.status) for item in attempts] == [
        (first.claim.attempt_id, "expired"),
        (second.claim.attempt_id, "failed"),
        (third.claim.attempt_id, "completed"),
    ]
    assert ResearchMemoFailure.model_validate(attempts[1].failure_snapshot) == cancelled
    with pytest.raises(ClaimLostError):
        await write("publish", first.claim.token)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_existing_run_keeps_saved_configuration_and_rejects_changed_publication(
    financial_run, subtests
):
    scope, _, sessions, claimed = financial_run
    payload = configuration().model_dump(exclude={"content_digest"})
    payload["prompt"] = "Changed current prompt."
    changed = type(configuration()).model_validate(payload)
    async with sessions() as session, session.begin():
        reused = await repository(session, sessions).ensure_run(
            **scope, configuration_factory=lambda: changed
        )
    assert reused.configuration == claimed.run.configuration
    for field in ("assessment_set_id", "financial_analysis_set_id"):
        with subtests.test(field=field):
            async with sessions() as session:
                with pytest.raises(ValueError, match="pinned"):
                    await repository(session, sessions).ensure_run(
                        **{**scope, field: uuid4()}
                    )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_new_run_rejects_missing_or_unsupported_configuration_and_terminal_jobs(
    publications, subtests
):
    scope, _, _, sessions = publications
    sec_scope = {**scope, "financial_analysis_set_id": None}
    rejected = {
        "no_configuration": ({}, "New memo runs require a configuration factory"),
        "filings_only_without_unavailability": (
            {
                **sec_scope,
                "configuration_factory": initial_filings_only_configuration,
            },
            "Filings-only memo requires saved financial unavailability",
        ),
    }
    for case, (arguments, message) in rejected.items():
        with subtests.test(case=case):
            async with sessions() as session:
                with pytest.raises(ValueError, match=message):
                    await repository(session, sessions).ensure_run(
                        **{**scope, **arguments}
                    )
    async with sessions() as session, session.begin():
        await session.execute(
            update(ResearchJob)
            .where(ResearchJob.id == scope["research_job_id"])
            .values(status="failed")
        )
    async with sessions() as session:
        with pytest.raises(ResearchJobInactiveError):
            await repository(session, sessions).ensure_run(
                **scope,
                configuration_factory=lambda: pytest.fail("Terminal job ran factory"),
            )
        assert (
            await repository(session, sessions).get_for_research_job(
                scope["research_job_id"], scope["user_id"]
            )
            is None
        )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_publication_rejects_output_over_the_pinned_byte_limit(publications):
    scope, _, _, sessions = publications
    payload = configuration().model_dump(exclude={"content_digest"})
    payload["execution_limits"]["max_output_bytes"] = len(
        memo().model_dump_json().encode("utf-8")
    )
    limited = type(configuration()).model_validate(payload)
    async with sessions() as session, session.begin():
        claimed = await repository(session, sessions).ensure_and_claim_run(
            **scope, configuration_factory=lambda: limited
        )
    async with sessions() as session:
        with pytest.raises(ValueError, match="exceeds the pinned byte limit"):
            await repository(session, sessions).publish(
                scope["research_job_id"],
                scope["user_id"],
                claimed.run.id,
                publication=MemoPublication.for_run(
                    claimed.run, memo("Saved memo, longer than its limit.")
                ),
                claim_token=claimed.claim.token,
            )


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_financial_recovery_rejects_corrupt_retained_snapshots(
    financial_run, subtests
):
    scope, financial, sessions, claimed = financial_run
    evidence_id = next(item.id for item in financial.references if item.kind == "quote")
    passage_id = next(iter(claimed.run.inputs.allowed_passages))
    async with sessions() as session, session.begin():
        store = repository(session, sessions)
        await store.publish(
            scope["research_job_id"],
            scope["user_id"],
            claimed.run.id,
            publication=MemoPublication.for_run(
                claimed.run,
                memo(f"[[passage:{passage_id}]] [[financial:{evidence_id}]]"),
            ),
            claim_token=claimed.claim.token,
        )
        row = await session.get(ResearchMemoRun, claimed.run.id)
        owned = copy.deepcopy(row.input_snapshot)
        owned["assessment_input"]["assessments"][0]["answer"] = (
            "Altered retained answer."
        )
        owned["content_digest"] = content_digest(
            {key: value for key, value in owned.items() if key != "content_digest"}
        )
        corruptions = {
            "input": {
                "input_snapshot": {
                    **row.input_snapshot,
                    "schema_version": "research-memo/unknown",
                }
            },
            "owned_input": {
                "input_snapshot": owned,
                "input_digest": owned["content_digest"],
            },
            "configuration": {
                "configuration_snapshot": {
                    **row.configuration_snapshot,
                    "prompt": "Corrupted instructions.",
                }
            },
            "references": {
                "output_snapshot": memo(f"[[financial:{uuid4()}]]").model_dump(
                    mode="json"
                )
            },
            "cited_evidence": {"cited_financial_evidence": []},
            "cited_passages": {"cited_passages": []},
        }
        for corruption, values in corruptions.items():
            with subtests.test(corruption=corruption):
                savepoint = await session.begin_nested()
                try:
                    # Simulate corrupted retained storage; writes are guarded.
                    await session.execute(
                        text(
                            "ALTER TABLE gold_research_memo_runs DISABLE TRIGGER research_memo_run_guard"
                        )
                    )
                    await session.execute(
                        update(ResearchMemoRun)
                        .where(ResearchMemoRun.id == claimed.run.id)
                        .values(**values)
                    )
                    await session.execute(
                        text(
                            "ALTER TABLE gold_research_memo_runs ENABLE TRIGGER research_memo_run_guard"
                        )
                    )
                    with pytest.raises(ValueError):
                        await store.get_for_research_job(
                            scope["research_job_id"], scope["user_id"]
                        )
                finally:
                    await savepoint.rollback()


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_database_guard_rejects_foreign_or_modified_original_selection(
    publications, subtests
):
    scope, _, financial, sessions = publications
    inputs = assemble_financial_memo_input(
        memo_fixtures.memo_input(publications),
        financial,
        financial_analysis_set_id=scope["financial_analysis_set_id"],
    )

    def forged(corruption):
        snapshot = inputs.snapshot()
        policy = configuration().model_dump(mode="json")
        financial_set_id = scope["financial_analysis_set_id"]
        if corruption == "financial_selection":
            financial_set_id = uuid4()
        elif corruption == "financial_snapshot":
            financial = json.loads(snapshot["financial_analysis"]["snapshot_json"])
            financial["content"]["sources"]["payloads"][0]["provider"] = (
                "forged-provider"
            )
            snapshot["financial_analysis"]["snapshot_json"] = json.dumps(financial)
        elif corruption == "formula_versions":
            snapshot["financial_analysis"]["formula_versions"] = ["forged-formula/v1"]
        elif corruption == "assessment_owner":
            snapshot["assessment_input"]["context"]["owner_user_id"] = str(uuid4())
        else:
            policy["validator_version"] = "passage-references/v1"
        return insert(ResearchMemoRun).values(
            id=uuid4(),
            research_job_id=scope["research_job_id"],
            assessment_set_id=scope["assessment_set_id"],
            financial_analysis_set_id=financial_set_id,
            input_snapshot=snapshot,
            input_digest=inputs.content_digest,
            configuration_snapshot=policy,
            configuration_digest=policy["content_digest"],
        )

    async with sessions() as session, session.begin():
        for corruption in (
            "financial_selection",
            "financial_snapshot",
            "assessment_owner",
            "version_pair",
            "formula_versions",
        ):
            with subtests.test(corruption=corruption):
                await assert_guard_rejects(session, forged(corruption))
