"""Real auth/admission routes with a disposable Postgres and controlled worker.

Only dispatch and saved memo content are controlled. No pipeline or paid API runs.
Jobs are created and moved through their lifecycle by the backend's own submission
and lifecycle code, so database invariants live only in the backend.
The production application never imports this module or its test-control routes.
"""

import argparse
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
import uvicorn
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from app.api.auth import get_current_user, router as auth_router
from app.config.settings import settings
from app.api.dependencies import get_object_storage
from app.api.endpoints.research_jobs import router as research_router
from app.services.research_jobs.pipeline import start_research_job
from app.services.research_jobs import submissions
from app.services.accounts import provision_trial_user
from app.task_queue.worker import run_analysis_task
from database.accounts.models import BrowserSession, UserTable
from database.research_jobs.models import (
    ResearchJob,
    Status,
    UserRunQuota,
)
from database.session import get_db
from database.crud.research_jobs.lifecycle import ResearchJobLifecycle
from database.crud.research_jobs.jobs import ResearchJobRepository


ALEMBIC_DIRECTORY = Path(__file__).parents[3] / "alembic"


def migrate_database(database_url: str) -> None:
    """Build the schema with ``alembic upgrade head``, as deployments do."""
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIRECTORY))
    with patch.object(settings, "database_url", database_url):
        command.upgrade(config, "head")


class ProvisionRequest(BaseModel):
    require_password_change: bool = True
    tickers: list[str] = Field(default_factory=list)
    allowance: int = Field(default=2, ge=0)


class ExpiryRequest(BaseModel):
    user_id: UUID


class JobStateRequest(BaseModel):
    job_id: UUID
    status: Status


def browser_test_app(database_url: str) -> FastAPI:
    """Compose production handlers with isolated browser-test persistence."""
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    saved_memos: dict[UUID, dict[str, object]] = {}

    async def controlled_dispatch(job_id: UUID) -> object:
        # The API only needs acknowledgement for wait=false. Outcomes are driven
        # explicitly through /__test/job-state, never through a model or queue.
        return object()

    async def advance(job: ResearchJob, status: Status) -> bool:
        """Move a job as the worker would; False when the backend refuses."""
        if status == Status.PENDING:
            return job.status == Status.PENDING
        if status == Status.RUNNING:
            return (
                await start_research_job(job.id, session_factory=sessions) is not None
            )
        if status in (Status.FAILED, Status.INSUFFICIENT_EVIDENCE):
            async with sessions() as session, session.begin():
                lifecycle = ResearchJobLifecycle(session)
                if status == Status.FAILED:
                    return await lifecycle.fail_preparation(
                        job.id, RuntimeError("Browser test failure")
                    )
                return await lifecycle.conclude_insufficient_evidence(
                    job.id, job.user_id
                )
        # Real completion publishes a memo from saved evidence, which this
        # fixture replaces with fixed content. Backend tests cover publication.
        async with sessions() as session, session.begin():
            await ResearchJobLifecycle(session).complete_memo(job.id)
        return True

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(migrate_database, database_url)
        try:
            with patch.object(run_analysis_task, "kiq", controlled_dispatch):
                yield
        finally:
            await engine.dispose()

    app = FastAPI(lifespan=lifespan)

    async def database() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = database
    # Default-only submissions never touch storage. A sentinel avoids constructing
    # a real cloud adapter and makes unexpected storage use fail the fixture.
    app.dependency_overrides[get_object_storage] = lambda: None
    app.include_router(auth_router)

    @app.get("/research-jobs/{job_id}/memo")
    async def saved_memo(
        job_id: UUID,
        db: AsyncSession = Depends(database),
        user: UserTable = Depends(get_current_user),
    ) -> dict[str, object]:
        owned = await ResearchJobRepository(db).get_by_id_private(job_id, user.id)
        if owned is None or job_id not in saved_memos:
            raise HTTPException(404, "Research job result not found")
        return saved_memos[job_id]

    app.include_router(research_router)

    @app.get("/__test/health")
    async def health() -> dict[str, bool]:
        return {"ready": True}

    @app.post("/__test/provision")
    async def provision(
        request: ProvisionRequest, db: AsyncSession = Depends(database)
    ) -> dict[str, str | UUID]:
        credentials = await provision_trial_user(db)
        user = await db.scalar(
            select(UserTable).where(UserTable.username == credentials.username)
        )
        if user is None:
            raise RuntimeError("Provisioning did not create the fixture account")
        user.must_change_password = request.require_password_change
        quota = await db.get(UserRunQuota, user.id)
        if quota is None:
            raise RuntimeError("Provisioning did not grant fixture allowance")
        # History submissions are charged, leaving the requested allowance.
        quota.run_limit = request.allowance + len(request.tickers)
        await db.commit()
        statuses = list(Status)
        for index, ticker in enumerate(request.tickers):
            submitted = await submissions.submit(
                controlled_dispatch,
                db=db,
                user=user,
                ticker=ticker,
                prompt=None,
                documents=None,
                storage=None,
            )
            status = statuses[index % len(statuses)]
            if not await advance(submitted.job, status):
                raise RuntimeError(f"Fixture history job could not become {status}")
        return {
            "id": user.id,
            "username": credentials.username,
            "password": credentials.temporary_password,
        }

    @app.get("/__test/configuration/{job_id}")
    async def configuration_snapshot(
        job_id: UUID, db: AsyncSession = Depends(database)
    ) -> dict[str, object]:
        from database.crud.documents.sec_retrieval_configurations import (
            SecRetrievalConfigurationRepository,
        )

        job = await db.get(ResearchJob, job_id)
        if job is None or job.sec_retrieval_configuration_id is None:
            raise HTTPException(404, "Fixture configuration not found")
        saved = await SecRetrievalConfigurationRepository(db).get_for_research_job(
            job.sec_retrieval_configuration_id, job.id, job.user_id
        )
        if saved is None:
            raise HTTPException(404, "Fixture configuration not found")
        return saved.configuration.model_dump(mode="json")

    @app.post("/__test/expire-sessions")
    async def expire(
        request: ExpiryRequest, db: AsyncSession = Depends(database)
    ) -> dict[str, bool]:
        if await db.get(UserTable, request.user_id) is None:
            raise HTTPException(404, "Fixture user not found")
        await db.execute(
            update(BrowserSession)
            .where(BrowserSession.user_id == request.user_id)
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await db.commit()
        return {"expired": True}

    @app.post("/__test/job-state")
    async def job_state(
        request: JobStateRequest, db: AsyncSession = Depends(database)
    ) -> dict[str, bool]:
        job = await db.get(ResearchJob, request.job_id)
        if job is None:
            raise HTTPException(404, "Fixture job not found")
        if not await advance(job, request.status):
            raise HTTPException(409, f"The job cannot become {request.status}")
        if request.status == Status.COMPLETED:
            saved_memos[job.id] = {
                "memo_id": str(uuid4()),
                "research_job_id": str(job.id),
                "ticker": job.ticker,
                "assessment_set_id": str(uuid4()),
                "assessment_batch_id": str(uuid4()),
                "created_at": "2026-11-12T10:00:00Z",
                "completed_at": "2026-11-12T10:05:00Z",
                "research_memo": (
                    "# A company in context\n\nSaved research, connected to the evidence.\n\n"
                    "| Metric | Current |\n| --- | --- |\n| Revenue | $120 million |\n\n"
                    "[[passage:11111111-1111-4111-8111-111111111111]]\n\n"
                    "<script>window.memoInjected = true</script>\n\n"
                    "![Untrusted image](https://example.invalid/tracking.png)\n\n"
                    "[Unsafe link](javascript:alert(1))"
                ),
                "assumptions": [
                    {
                        "premise": "Normalised margins remain stable.",
                        "basis": "The saved historical comparison.",
                        "uncertainty": "Demand may soften.",
                        "implications": "Lower demand would reduce cash generation.",
                    }
                ],
                "ranked_research_backlog": [
                    {
                        "question": "How durable is demand?",
                        "impact": "high",
                        "uncertainty": "high",
                        "rationale": "Demand drives the margin view.",
                        "evidence_needed": "Segment order trends.",
                        "possible_implications": "A more cautious margin assumption.",
                    },
                    {
                        "question": "Will working capital normalise?",
                        "impact": "medium",
                        "uncertainty": "low",
                        "rationale": "Cash conversion may vary.",
                        "evidence_needed": "Receivable ageing.",
                        "possible_implications": "Different free cash flow timing.",
                    },
                ],
                "cited_passages": [],
                "cited_financial_evidence": [],
                "financial_analysis": {"fixture": "saved comparison"},
            }
        return {"updated": True}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    with PostgresContainer("pgvector/pgvector:1.0.0-pg16") as postgres:
        database_url = (
            f"postgresql+psycopg://{postgres.username}:{postgres.password}@"
            f"{postgres.get_container_host_ip()}:{postgres.get_exposed_port(5432)}/"
            f"{postgres.dbname}"
        )
        uvicorn.run(
            browser_test_app(database_url),
            host="127.0.0.1",
            port=args.port,
            log_level="warning",
        )
