"""Immutable configuration registration and recovery through the repository."""

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from sqlalchemy import delete, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    load_retrieval_configuration,
    SecRetrievalConfiguration,
)
from database.research_jobs.models import ResearchJob
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.documents.models import SecRetrievalConfiguration as ConfigurationRow
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)


SEC_CONFIGURATION_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "sec_evidence"
    / "champion-v2.yaml"
)


async def owner_id(session: AsyncSession, job_id: UUID) -> UUID:
    job = await session.get(ResearchJob, job_id)
    assert job is not None
    return job.user_id


async def test_registration_recovers_complete_snapshot_by_id(
    get_session: AsyncSession, valid_research_job_id: UUID
) -> None:
    user_id = await owner_id(get_session, valid_research_job_id)
    configuration = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE)
    repository = SecRetrievalConfigurationRepository(get_session)

    registered = await repository.register(configuration, owner_user_id=user_id)
    get_session.expunge_all()
    recovered = await repository.get_by_id_private(registered.id, user_id)

    assert recovered == registered
    assert registered.configuration == configuration
    assert registered.owner_user_id == user_id
    assert registered.scope == "user_private"
    assert registered.created_at.tzinfo is not None


async def test_reuse_is_scoped_and_job_execution_requires_ownership(
    get_session: AsyncSession,
    valid_research_job_id: UUID,
    other_research_job_id: UUID,
) -> None:
    owner = await owner_id(get_session, valid_research_job_id)
    stranger = await owner_id(get_session, other_research_job_id)
    configuration = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE)
    repository = SecRetrievalConfigurationRepository(get_session)
    private = await repository.register(configuration, owner_user_id=owner)
    assert await repository.register(configuration, owner_user_id=owner) == private
    other = await repository.register(configuration, owner_user_id=stranger)
    shared = await repository.register(configuration, owner_user_id=None)
    assert await repository.register(configuration, owner_user_id=None) == shared
    assert len({private.id, other.id, shared.id}) == 3
    assert await repository.get_by_id_private(private.id, stranger) is None
    assert await repository.get_by_id_private(uuid4(), owner) is None
    assert await repository.get_by_id_private(shared.id, stranger) == shared
    assert shared.scope == "application_default" and shared.owner_user_id is None
    pinned_job = await ResearchJobRepository(get_session).create(
        ResearchJob(
            user_id=owner, ticker="AAPL", sec_retrieval_configuration_id=private.id
        )
    )
    assert (
        await repository.get_for_research_job(private.id, pinned_job.id, owner)
        == private
    )
    assert (
        await repository.get_for_research_job(shared.id, pinned_job.id, owner) is None
    )
    assert (
        await repository.get_for_research_job(private.id, valid_research_job_id, owner)
        is None
    )
    assert (
        await repository.get_for_research_job(
            private.id, valid_research_job_id, stranger
        )
        is None
    )
    assert (
        await repository.get_for_research_job(
            private.id, other_research_job_id, stranger
        )
        is None
    )


async def test_provenance_is_retained_in_separate_records_without_eval_lookup(
    get_session: AsyncSession, valid_research_job_id: UUID
) -> None:
    owner = await owner_id(get_session, valid_research_job_id)
    repository = SecRetrievalConfigurationRepository(get_session)
    original = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE)
    payload = original.model_dump(mode="json")
    payload["provenance"] = {"source_eval_run_id": str(uuid4())}
    alternate = SecRetrievalConfiguration.model_validate(payload)
    first = await repository.register(original, owner_user_id=owner)
    second = await repository.register(alternate, owner_user_id=owner)
    assert first.id != second.id
    assert first.configuration.execution_digest == second.configuration.execution_digest
    assert await repository.get_by_id_private(first.id, owner) == first
    assert await repository.get_by_id_private(second.id, owner) == second
    assert await repository.register(alternate, owner_user_id=owner) == second


async def test_changed_execution_requires_new_version_and_rejects_stale_digest(
    get_session: AsyncSession, valid_research_job_id: UUID
) -> None:
    owner = await owner_id(get_session, valid_research_job_id)
    repository = SecRetrievalConfigurationRepository(get_session)
    original = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE)
    first = await repository.register(original, owner_user_id=owner)
    with pytest.raises(ValidationError, match="execution_digest"):
        await repository.register(
            original.model_copy(update={"execution_digest": "0" * 64}),
            owner_user_id=owner,
        )
    payload = original.model_dump(mode="json", exclude={"execution_digest"})
    payload["execution_settings"]["evidence_selection"]["k"] = 9
    changed = SecRetrievalConfiguration.model_validate(payload)
    with pytest.raises(ValueError, match="conflicting execution"):
        await repository.register(changed, owner_user_id=owner)
    payload["version"] = f"{payload['version']}-changed"
    second = await repository.register(
        SecRetrievalConfiguration.model_validate(payload), owner_user_id=owner
    )
    assert second.id != first.id
    assert second.configuration.execution_digest != first.configuration.execution_digest
    # The same identity may describe different settings in another scope.
    assert (
        await repository.register(changed, owner_user_id=None)
    ).configuration == changed


@pytest.mark.parametrize("different_execution", [False, True])
@pytest.mark.parametrize("different_provenance", [False, True])
async def test_concurrent_registration_reuses_or_rejects_conflicting_versions(
    get_engine: AsyncEngine, different_execution: bool, different_provenance: bool
) -> None:
    sessions = async_sessionmaker(get_engine, expire_on_commit=False)
    payload = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
        mode="json"
    )
    payload["configuration_id"] = f"race-{uuid4()}"
    first = SecRetrievalConfiguration.model_validate(payload)
    if different_execution:
        payload.pop("execution_digest")
        payload["execution_settings"]["evidence_selection"]["k"] = 9
    if different_provenance:
        payload["provenance"] = {"source_eval_run_id": str(uuid4())}
    second = SecRetrievalConfiguration.model_validate(payload)
    ready = asyncio.Event()
    arrivals = 0

    async def register(configuration: SecRetrievalConfiguration):
        nonlocal arrivals
        async with sessions() as session, session.begin():
            arrivals += 1
            if arrivals == 2:
                ready.set()
            await ready.wait()
            return await SecRetrievalConfigurationRepository(session).register(
                configuration, owner_user_id=None
            )

    try:
        outcomes = await asyncio.gather(
            register(first), register(second), return_exceptions=True
        )
        if different_execution:
            errors = [outcome for outcome in outcomes if isinstance(outcome, Exception)]
            assert len(errors) == 1
            assert isinstance(errors[0], ValueError)
            assert "conflicting execution" in str(errors[0])
        else:
            assert all(not isinstance(outcome, Exception) for outcome in outcomes)
            if different_provenance:
                assert outcomes[0] != outcomes[1]
            else:
                assert outcomes[0] == outcomes[1]
    finally:
        async with sessions() as session, session.begin():
            await session.execute(
                delete(ConfigurationRow).where(
                    ConfigurationRow.configuration_id == first.configuration_id
                )
            )


@pytest.mark.parametrize(
    "changes",
    [
        {"configuration_id": "renamed"},
        {"version": "v2"},
        {"execution_settings": {}},
        {"execution_digest": "0" * 64},
        {"scope": "application_default", "owner_user_id": None},
        {"provenance": {}},
        {"created_at": "2000-01-01T00:00:00Z"},
        {"id": uuid4()},
    ],
)
async def test_database_rejects_direct_updates(
    get_session: AsyncSession, valid_research_job_id: UUID, changes: dict
) -> None:
    owner = await owner_id(get_session, valid_research_job_id)
    repository = SecRetrievalConfigurationRepository(get_session)
    registered = await repository.register(
        load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE), owner_user_id=owner
    )
    with pytest.raises(DBAPIError, match="immutable"):
        async with get_session.begin_nested():
            await get_session.execute(
                update(ConfigurationRow)
                .where(ConfigurationRow.id == registered.id)
                .values(**changes)
            )
    assert await repository.get_by_id_private(registered.id, owner) == registered


@pytest.mark.parametrize(
    "corruption", ["execution_digest", "question_digest", "missing_setting"]
)
async def test_recovery_verifies_stored_snapshot(
    get_session: AsyncSession, valid_research_job_id: UUID, corruption: str
) -> None:
    owner = await owner_id(get_session, valid_research_job_id)
    payload = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
        mode="json"
    )
    if corruption == "execution_digest":
        payload["execution_digest"] = "0" * 64
    elif corruption == "question_digest":
        payload["execution_settings"]["question_set"]["content_digest"] = "0" * 64
    else:
        payload["execution_settings"]["embedding_policy"].pop("batch_size")
    row = ConfigurationRow(**payload, scope="user_private", owner_user_id=owner)
    get_session.add(row)
    await get_session.flush()
    with pytest.raises(ValueError):
        await SecRetrievalConfigurationRepository(get_session).get_by_id_private(
            row.id, owner
        )
