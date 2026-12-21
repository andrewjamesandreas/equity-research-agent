import os
import asyncio
import subprocess
import pytest

# Set dummy credentials BEFORE importing application code to bypass aggressive Google SDK import checks
os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = "/dev/null"
os.environ["GEMINI_API_KEY"] = "dummy"
os.environ["LITELLM_MASTER_KEY"] = "sk-test"
# Settings require these secrets; tests never reach a real service with them.
os.environ["SECRET_KEY"] = "pytest-only-jwt-signing-key-not-for-deployment"
os.environ["STORAGE_KEY"] = "pytest-storage-key"
os.environ["STORAGE_SECRET"] = "pytest-storage-secret"
# Use each test client's own origin even when a developer has set one in .env.
os.environ["BROWSER_ORIGIN"] = ""

import uuid
from pathlib import Path
from typing import AsyncGenerator, Generator
from types import SimpleNamespace
from sqlalchemy.ext.asyncio.engine import AsyncEngine
from testcontainers.postgres import PostgresContainer
from schema_setup import (
    ReusableCommittedSchema,
    dump_migrated_schema_ddl,
    migrate_database,
)
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

# Register the same complete model graph used by application and migration startup.
import database.model_registry  # noqa: F401

from database.accounts.models import UserTable
from database.research_jobs.models import ResearchJob

from app.services.documents.regulatory_filings import policies
from app.config.strict_yaml_loader import load_yaml_mapping
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)

# A Git hook that runs in a worktree exports GIT_DIR and related
# variables for the repository it runs in. Remove them so the git commands that
# tests start act on their own temporary repositories, not the developer's.
for _name in subprocess.run(
    ["git", "rev-parse", "--local-env-vars"],
    capture_output=True,
    text=True,
    check=True,
).stdout.split():
    os.environ.pop(_name, None)


@pytest.fixture
def phase_timeout(monkeypatch):
    """Keep a real timeout unarmed until the test reaches its intended phase."""

    def install(module, *, seconds):
        scope = asyncio.timeout(None)

        def timeout(configured_seconds):
            assert configured_seconds == seconds
            return scope

        monkeypatch.setattr(
            module,
            "asyncio",
            SimpleNamespace(
                timeout=timeout,
                CancelledError=asyncio.CancelledError,
            ),
        )
        return scope

    return install


@pytest.fixture
def question_provider_redis(monkeypatch):
    """Replace only the external Redis service, running the real admission scripts."""
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeRedis
    from redis.asyncio import Redis
    from app.config.settings import settings

    server = FakeServer()
    admission_waiting = asyncio.Event()

    class ObservedRedis(FakeRedis):
        async def execute_command(self, *args, **kwargs):
            result = await super().execute_command(*args, **kwargs)
            # Admission returns a remaining TTL; settlement returns only 0 or 1.
            if args[0] == "EVAL" and isinstance(result, int) and result > 1:
                admission_waiting.set()
            return result

    monkeypatch.setattr(
        Redis, "from_url", lambda *args, **kwargs: ObservedRedis(server=server)
    )
    monkeypatch.setattr(settings, "question_provider_requests_per_minute", 10_000)
    monkeypatch.setattr(settings, "question_provider_tokens_per_minute", 100_000_000)
    return admission_waiting


@pytest.fixture(scope="session")
def sec_retrieval_configuration() -> SecRetrievalConfiguration:
    """Share the immutable v2 snapshot and its fixture-owned Question Set."""
    path = Path(__file__).parent / "fixtures" / "sec_evidence" / "champion-v2.yaml"
    return load_retrieval_configuration(path)


def pytest_configure(config: pytest.Config) -> None:
    """Use the tracked policy catalog before test modules resolve policies."""
    catalog = (
        Path(__file__).parent
        / "fixtures"
        / "regulatory_filings"
        / "chunking_policies.yaml"
    )
    # Fixtures run after collection, but tests also resolve policies at import time.
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        policies, "load_yaml_mapping", lambda path: load_yaml_mapping(catalog)
    )
    policies._policy_catalog.cache_clear()
    config.add_cleanup(monkeypatch.undo)
    config.add_cleanup(policies._policy_catalog.cache_clear)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark tests backed by the shared Testcontainers database as integration tests."""
    for item in items:
        if "postgres_container" in item.fixturenames:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def postgres_server() -> Generator[PostgresContainer, None, None]:
    """Starts a temporary Docker container for PostgreSQL."""
    # This disposable database tests SQL and transaction semantics, not crash
    # recovery. Avoid disk flushes for every migration and committed test write.
    container = PostgresContainer("pgvector/pgvector:1.0.0-pg16").with_command(
        "postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off"
    )
    with container as postgres:
        yield postgres


@pytest.fixture(scope="session")
def postgres_container(postgres_server: PostgresContainer) -> str:
    """Return the container's administrative SQLAlchemy URL."""
    host = postgres_server.get_container_host_ip()
    port = postgres_server.get_exposed_port(5432)
    user = postgres_server.username
    password = postgres_server.password
    dbname = postgres_server.dbname
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{dbname}"


@pytest.fixture(scope="session")
async def get_engine(postgres_container: str):
    """Share one engine over the public schema that the migrations build."""
    migrate_database(postgres_container)
    engine = create_async_engine(postgres_container, echo=False)
    yield engine
    await engine.dispose()


@pytest.fixture
async def get_session(
    get_engine: AsyncEngine,
    request: pytest.FixtureRequest,
    committed_schema: ReusableCommittedSchema,
) -> AsyncGenerator[AsyncSession, None]:
    """Rollback by default; opt into a private schema for independent connections.

    Use ``parametrize("get_session", ["committed"], indirect=True)`` when
    workers need to see committed setup through separate engine connections.
    Committed tests share one per-process schema that is emptied after each test.
    """
    isolation = getattr(request, "param", "rollback")
    if isolation not in {"rollback", "committed"}:
        raise ValueError(f"Unsupported test session isolation: {isolation}")
    if isolation == "committed":
        await committed_schema.prepare(get_engine)
        engine = create_async_engine(
            get_engine.url,
            connect_args={"options": f"-csearch_path={committed_schema.name},public"},
        )
        try:
            async with engine.connect() as conn:
                async with AsyncSession(conn, expire_on_commit=False) as session:
                    yield session
        finally:
            await engine.dispose()
            await committed_schema.reset(get_engine)
        return

    async with get_engine.connect() as conn:
        transaction = await conn.begin()

        session_factory = async_sessionmaker(
            bind=conn, class_=AsyncSession, expire_on_commit=False
        )

        async with session_factory() as session:
            yield session

        await transaction.rollback()


@pytest.fixture(scope="session")
def committed_schema_ddl(
    postgres_server: PostgresContainer, get_engine: AsyncEngine
) -> str:
    """Capture the migrated schema once, for replay into private schemas.

    Requesting ``get_engine`` orders the capture after it runs the migrations.
    """
    return dump_migrated_schema_ddl(postgres_server)


@pytest.fixture(scope="session")
def committed_schema(committed_schema_ddl: str) -> ReusableCommittedSchema:
    """Build lazily, so rollback-only runs never create the private schema.

    The schema is not dropped: it disappears with this process's container.
    """
    return ReusableCommittedSchema(committed_schema_ddl)


@pytest.fixture
async def valid_research_job_id(get_session: AsyncSession) -> uuid.UUID:
    """Provides a valid ResearchJob ID by creating a user and job in the DB."""

    user = UserTable(
        username=f"test_user_{uuid.uuid4().hex[:8]}",
        email=f"test_{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    get_session.add(user)
    await get_session.flush()

    research_job = ResearchJob(user_id=user.id, ticker="AAPL", status="pending")
    get_session.add(research_job)
    await get_session.flush()
    return research_job.id


@pytest.fixture
async def other_research_job_id(get_session: AsyncSession) -> uuid.UUID:
    """Provide a second ResearchJob for isolation tests."""
    user = UserTable(
        username=f"other_user_{uuid.uuid4().hex[:8]}",
        email=f"other_{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    get_session.add(user)
    await get_session.flush()

    research_job = ResearchJob(
        user_id=user.id,
        ticker="AAPL",
        status="pending",
    )
    get_session.add(research_job)
    await get_session.flush()
    return research_job.id
