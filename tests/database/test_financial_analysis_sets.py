"""Selected financial publications through the owned, detached publication seam."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError

from app.domain.standardized_facts.metrics import StandardMetric
from app.external_apis.adapters.resolver import ProviderResolver
from app.domain.financial_payloads import TtmAcquisitionStatus
from database.financial.provider_payloads import BronzeProviderPayload
from database.research_jobs.models import ResearchJob
from database.crud.financial.acquisitions import FinancialAcquisitionRepository
from database.crud.financial.analysis_sets import FinancialAnalysisSetRepository
from database.financial.analysis_sets import GoldFinancialAnalysisSet
from database.financial.standardized_facts import SilverTtmSnapshot

import financial_publication_fixtures

OBSERVED = financial_publication_fixtures.OBSERVED
selected = financial_publication_fixtures.selected


async def saved_set(sessions, job, owner):
    async with sessions() as session:
        return await FinancialAnalysisSetRepository(session).get_for_research_job(
            job, owner
        )


async def saved_evidence(sessions, job, owner, set_id, reference_id):
    async with sessions() as session:
        return await FinancialAnalysisSetRepository(session).get_evidence(
            job, owner, set_id, reference_id
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_publishes_full_owned_analysis_and_reloads_without_provider_interpretation(
    selected, monkeypatch, subtests
):
    publish, job, owner, sessions = selected
    first = await publish(job, owner)

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "Recovery must use original saved interpretation and results"
        )

    monkeypatch.setattr(ProviderResolver, "for_payloads", forbidden)
    assert await publish(job, owner) == first
    assert await saved_set(sessions, job, owner) == first
    assert first.content.preparation.inputs.quote.market_price == 123
    assert len(first.content.peer_comparison.metrics) == 42
    roe = next(
        item
        for item in first.content.peer_comparison.metrics
        if item.metric == "return_on_equity"
    )
    assert roe.median == 0.3
    assert roe.valid_count == 3
    statement = first.content.preparation.inputs.financial_drafts[0]
    assert statement.period == "Q2"
    assert statement.fiscal_period_end.date().isoformat() == "2026-06-30"
    assert statement.filing_date.date().isoformat() == "2026-08-01"
    assert statement.source_observed_at == OBSERVED
    assert first.content.calculations
    assert any(item.exclusion_reasons for item in first.content.calculations)
    calculation = next(item for item in first.references if item.kind == "calculation")
    evidence = await saved_evidence(sessions, job, owner, first.id, calculation.id)
    assert evidence.set_id == first.id
    assert evidence.sources == first.content.sources
    assert evidence.observation.formula_id.endswith("v1")
    assert evidence.observation.inputs

    def resolve(kind, matches=lambda evidence: True):
        evidence = next(
            evidence
            for item in first.references
            if item.kind == kind
            and matches(evidence := first.resolve_evidence(item.id))
        )
        assert evidence.sources == first.content.sources
        return evidence

    with subtests.test(kind="statement"):
        observed = resolve(
            "statement", lambda item: item.observation.kind == "income_statement"
        ).observation
        assert observed.symbol == "AAPL"
        assert observed.period == "Q2"
        assert observed.fiscal_year == 2026
        assert observed.source_observed_at == OBSERVED
        assert observed.key_line_items[StandardMetric.REVENUE] == 100
        assert observed.currency == "USD"
        assert "document_id" not in observed.model_dump()
        assert "source_url" not in observed.model_dump()
    with subtests.test(kind="quote"):
        quote = resolve("quote").observation
        assert (quote.market_price, quote.currency) == (123, "USD")
    with subtests.test(kind="ttm"):
        ttm = resolve("ttm").observation
        assert ttm.provider == "FMP"
        assert ttm.measures
        assert ttm.bronze_snapshot_id > 0
    with subtests.test(kind="peer_metric"):
        evidence = resolve(
            "peer_metric", lambda item: item.observation.metric == "return_on_equity"
        )
        assert evidence.observation.formula_id == "peer.unweighted_median.v1"
        assert evidence.observation.included_symbols == ("MSFT", "GOOG", "META")
        assert [item.measure.value for item in evidence.observation.peers] == [
            0.2,
            0.3,
            0.4,
        ]
        assert len(evidence.ttm_snapshots) == 4


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_concurrent_publications_return_one_set_and_all_same_reference_ids(
    selected,
):
    publish, job, owner, _ = selected
    first, second = await asyncio.gather(publish(job, owner), publish(job, owner))
    assert first == second
    assert len({item.id for item in first.references}) == len(first.references)
    assert {item.kind for item in first.references} == {
        "statement",
        "quote",
        "ttm",
        "calculation",
        "peer_metric",
    }


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_owned_reads_reject_other_users_jobs_and_foreign_references(
    selected, other_research_job_id, get_session
):
    publish, job, owner, sessions = selected
    foreign = await get_session.get(ResearchJob, other_research_job_id)
    foreign_owner = foreign.user_id
    await get_session.commit()
    ready = await publish(job, owner)
    with pytest.raises(PermissionError):
        await publish(job, foreign_owner)
    with pytest.raises(PermissionError):
        await saved_set(sessions, job, foreign_owner)
    with pytest.raises(ValueError, match="does not belong"):
        await saved_evidence(sessions, job, owner, ready.id, uuid4())
    with pytest.raises(ValueError, match="does not belong"):
        await saved_evidence(
            sessions, foreign.id, foreign_owner, ready.id, ready.references[0].id
        )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "selected",
    [
        {"peer_failure": True},
        {"subject_unavailable": True, "partial_peer_failure": True},
    ],
    indirect=True,
)
async def test_optional_gaps_publish_without_inventing_coverage(selected):
    publish, job, owner, sessions = selected
    ready = await publish(job, owner)
    assert await saved_set(sessions, job, owner) == ready
    assert ready.content.preparation.inputs.quote.market_price == 123
    if ready.content.preparation.selections.peer_set_failure:
        assert ready.content.peer_comparison is None
        assert "peer_set_request_failed" in ready.content.gaps
        assert ready.content.preparation.peer_set is None
        return
    assert len(ready.content.peer_comparison.metrics) == 42
    assert ready.content.ttm_snapshots[0].acquisition_status == (
        TtmAcquisitionStatus.UNAVAILABLE
    )
    assert any(item.startswith("ttm:AAPL:") for item in ready.content.gaps)
    assert any(item.startswith("ttm:META:") for item in ready.content.gaps)
    roe = next(
        item
        for item in ready.content.peer_comparison.metrics
        if item.metric == "return_on_equity"
    )
    assert roe.subject.exclusion_reasons
    assert roe.valid_count == 2


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"missing_quote": True}, {"pending_ttm": True}], indirect=True
)
async def test_required_or_pending_outcomes_prevent_any_publication(selected):
    publish, job, owner, sessions = selected
    with pytest.raises(ValueError, match="selected statements and quote|pending TTM"):
        await publish(job, owner)
    assert await saved_set(sessions, job, owner) is None
    async with sessions() as session:
        assert not list(await session.scalars(select(SilverTtmSnapshot)))


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("selected", [{"missing_peer_ttm": True}], indirect=True)
async def test_selection_missing_peer_ttm_outcome_is_rejected_naming_the_peer(
    selected,
):
    publish, job, owner, sessions = selected
    with pytest.raises(
        ValueError,
        match=r"TTM requests differ from the subject and Peer Set: "
        r"missing \['MSFT'\], unexpected \[\]",
    ):
        await publish(job, owner)
    assert await saved_set(sessions, job, owner) is None
    async with sessions() as session:
        assert not list(await session.scalars(select(SilverTtmSnapshot)))


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_publication_failure_rolls_back_new_silver_interpretations(selected):
    publish, job, owner, sessions = selected
    async with sessions() as session, session.begin():
        await session.execute(
            text("""
            CREATE FUNCTION reject_test_publication() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'simulated publication failure'; END; $$
        """)
        )
        await session.execute(
            text("""
            CREATE TRIGGER reject_test_publication AFTER INSERT ON gold_financial_analysis_sets
            FOR EACH ROW EXECUTE FUNCTION reject_test_publication()
        """)
        )
    try:
        with pytest.raises(DBAPIError, match="simulated publication failure"):
            await publish(job, owner)
        assert await saved_set(sessions, job, owner) is None
        async with sessions() as session:
            assert not list(await session.scalars(select(SilverTtmSnapshot)))
    finally:
        # Restore the catalog so the committed schema resets without a rebuild.
        async with sessions() as session, session.begin():
            await session.execute(
                text(
                    "DROP TRIGGER reject_test_publication ON gold_financial_analysis_sets"
                )
            )
            await session.execute(text("DROP FUNCTION reject_test_publication()"))


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("field", ["snapshot", "references", "source", "silver"])
async def test_corrupt_saved_snapshots_manifests_or_retained_sources_are_rejected(
    selected, field
):
    publish, job, owner, sessions = selected
    ready = await publish(job, owner)
    async with sessions() as session, session.begin():
        if field in {"snapshot", "references"}:
            await session.execute(
                text(
                    "ALTER TABLE gold_financial_analysis_sets DISABLE TRIGGER financial_analysis_set_guard"
                )
            )
            values = (
                {
                    "snapshot": {
                        **ready.content.model_dump(mode="json"),
                        "gaps": ["corrupt"],
                    }
                }
                if field == "snapshot"
                else {"references": []}
            )
            await session.execute(
                update(GoldFinancialAnalysisSet)
                .where(GoldFinancialAnalysisSet.id == ready.id)
                .values(**values)
            )
            await session.execute(
                text(
                    "ALTER TABLE gold_financial_analysis_sets ENABLE TRIGGER financial_analysis_set_guard"
                )
            )
        elif field == "source":
            await session.execute(
                text("ALTER TABLE bronze_provider_payloads DISABLE TRIGGER USER")
            )
            await session.execute(
                update(BronzeProviderPayload)
                .where(BronzeProviderPayload.id == ready.content.sources.payloads[0].id)
                .values(observed_at=datetime(2026, 9, 1, tzinfo=timezone.utc))
            )
            await session.execute(
                text("ALTER TABLE bronze_provider_payloads ENABLE TRIGGER USER")
            )
        else:
            await session.execute(
                update(SilverTtmSnapshot)
                .where(SilverTtmSnapshot.id == ready.content.ttm_snapshots[0].id)
                .values(snapshot={})
            )
    with pytest.raises(ValueError):
        await saved_set(sessions, job, owner)


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_database_prevents_publication_mutation_deletion_and_new_membership(
    selected,
):
    publish, job, owner, sessions = selected
    ready = await publish(job, owner)
    for statement in (
        update(GoldFinancialAnalysisSet)
        .where(GoldFinancialAnalysisSet.id == ready.id)
        .values(snapshot_digest="f" * 64),
        delete(GoldFinancialAnalysisSet).where(GoldFinancialAnalysisSet.id == ready.id),
    ):
        async with sessions() as session:
            with pytest.raises(DBAPIError, match="immutable"):
                await session.execute(statement)
            await session.rollback()
    async with sessions() as session:
        with pytest.raises(DBAPIError, match="immutable"):
            await FinancialAcquisitionRepository(session).request_ttm_companies(
                job, owner, ("NEW",)
            )
        await session.rollback()
    assert await saved_set(sessions, job, owner) == ready


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_conflicting_results_and_detached_changes_cannot_alter_set_and_terminal_jobs_allow_only_recovery(
    selected,
):
    publish, job, owner, sessions = selected
    ready = await publish(job, owner)
    detached = await saved_set(sessions, job, owner)
    detached.content.preparation.inputs.quote.mapping_metadata["local_change"] = True
    assert await saved_set(sessions, job, owner) == ready
    async with sessions() as session, session.begin():
        changed = ready.content.model_copy(update={"gaps": ("conflict",)})
        with pytest.raises(ValueError, match="conflicts"):
            await FinancialAnalysisSetRepository(session).publish(job, owner, changed)
    async with sessions() as session, session.begin():
        await session.execute(
            update(ResearchJob).where(ResearchJob.id == job).values(status="completed")
        )
    assert await publish(job, owner) == ready
    assert await saved_set(sessions, job, owner) == ready
