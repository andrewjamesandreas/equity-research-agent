"""ResearchJob workflow versions: insert defaults, allowed values and pinning."""

from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError

from database.crud.research_jobs.jobs import ResearchJobRepository
from database.research_jobs.models import ResearchJob


async def test_orm_jobs_default_to_v2_raw_sql_keeps_v1_and_saved_version_is_immutable(
    get_session, valid_research_job_id
):
    repository = ResearchJobRepository(get_session)
    existing = await repository.get_by_id_internal(valid_research_job_id)
    orm_job = ResearchJob(user_id=existing.user_id, ticker="MSFT")
    raw_job_id = uuid4()

    await repository.create(orm_job)
    raw_version = await get_session.scalar(
        text("""INSERT INTO research_job (id, user_id, ticker, status, doc_upload)
        VALUES (:job, :owner, 'GOOG', 'pending', false)
        RETURNING workflow_version"""),
        {"job": raw_job_id, "owner": existing.user_id},
    )

    assert orm_job.workflow_version == "financial_memo/v2"
    assert raw_version == "financial_memo/v1"
    # Workers run only the saved version, so a database trigger pins it.
    with pytest.raises(IntegrityError, match="workflow version is immutable"):
        async with get_session.begin_nested():
            await get_session.execute(
                update(ResearchJob)
                .where(ResearchJob.id == orm_job.id)
                .values(workflow_version="financial_memo/v1")
            )


@pytest.mark.parametrize("version", ["unknown/v99", ""])
async def test_repository_rejects_invalid_workflow_versions(
    get_session, valid_research_job_id, version
):
    repository = ResearchJobRepository(get_session)
    existing = await repository.get_by_id_internal(valid_research_job_id)
    existing_version = existing.workflow_version
    with pytest.raises(IntegrityError, match="ck_research_job_workflow_version"):
        async with get_session.begin_nested():
            await repository.create(
                ResearchJob(
                    user_id=existing.user_id, ticker="AAPL", workflow_version=version
                )
            )
    assert (
        await repository.get_by_id_internal(valid_research_job_id)
    ).workflow_version == existing_version
