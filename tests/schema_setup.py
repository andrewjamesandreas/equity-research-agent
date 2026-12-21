"""Provision private test schemas from the Alembic-migrated PostgreSQL schema."""

from pathlib import Path
import re
import uuid

from alembic import command
from alembic.config import Config
from psycopg import AsyncConnection as PsycopgAsyncConnection
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from testcontainers.postgres import PostgresContainer

from app.config.settings import settings


ALEMBIC_DIRECTORY = Path(__file__).parents[1] / "alembic"
# Migrations build this schema, as they do in deployments; private schemas copy it.
MIGRATED_SCHEMA = "public"
# A replay runs in its caller's transaction and search path, so it omits pg_dump's
# psql meta-commands, session settings and the public schema's own statements.
DUMP_PREAMBLE_PREFIXES = (
    "\\",
    "SET ",
    "SELECT pg_catalog.set_config(",
    "CREATE SCHEMA public;",
    "COMMENT ON SCHEMA public ",
)
PUBLIC_QUALIFIER = re.compile(r"\bpublic\.")

# Each query describes one kind of schema object; together they detect DDL drift.
# Extension-owned functions, such as pgvector's, belong to no migrated schema.
CATALOG_QUERIES = (
    "SELECT c.relname, c.relkind::text FROM pg_class c JOIN pg_namespace n "
    "ON n.oid=c.relnamespace WHERE n.nspname=:schema ORDER BY 1,2",
    "SELECT c.relname, a.attname, format_type(a.atttypid,a.atttypmod), "
    "a.attnotnull, pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a "
    "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
    "LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum "
    "WHERE n.nspname=:schema AND a.attnum>0 AND NOT a.attisdropped ORDER BY 1,2",
    "SELECT c.relname, x.conname, pg_get_constraintdef(x.oid) "
    "FROM pg_constraint x JOIN pg_class c ON c.oid=x.conrelid "
    "JOIN pg_namespace n ON n.oid=c.relnamespace "
    "WHERE n.nspname=:schema ORDER BY 1,2",
    "SELECT c.relname, pg_get_indexdef(c.oid) FROM pg_class c "
    "JOIN pg_namespace n ON n.oid=c.relnamespace "
    "WHERE n.nspname=:schema AND c.relkind='i' ORDER BY 1",
    "SELECT c.relname, t.tgname, t.tgenabled::text, pg_get_triggerdef(t.oid) "
    "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
    "JOIN pg_namespace n ON n.oid=c.relnamespace "
    "WHERE n.nspname=:schema AND NOT t.tgisinternal ORDER BY 1,2",
    "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p "
    "JOIN pg_namespace n ON n.oid=p.pronamespace "
    "WHERE n.nspname=:schema AND NOT EXISTS (SELECT 1 FROM pg_depend d "
    "WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e') "
    "ORDER BY 1,2",
)


def migrate_database(url: str) -> None:
    """Build the public schema with ``alembic upgrade head``, as deployments do.

    A configuration without alembic.ini skips its logging setup, which would
    otherwise replace the test session's root logging configuration.
    """
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIRECTORY))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "database_url", url)
        command.upgrade(config, "head")


def dump_migrated_schema_ddl(container: PostgresContainer) -> str:
    """Capture the migrated schema as DDL that builds in the caller's search path.

    pg_dump runs inside the container, so its version always matches the server.
    Unqualified names resolve to the first schema on the replay's search path;
    pgvector's types stay reachable through ``public`` later on that path.
    """
    exit_code, (stdout, stderr) = container.get_wrapped_container().exec_run(
        [
            "pg_dump",
            "--schema-only",
            "--no-owner",
            "--no-privileges",
            f"--schema={MIGRATED_SCHEMA}",
            f"--username={container.username}",
            container.dbname,
        ],
        demux=True,
    )
    if exit_code != 0:
        raise RuntimeError(f"pg_dump of the migrated schema failed: {stderr!r}")
    statements = (
        line
        for line in stdout.decode().splitlines()
        if not line.startswith(DUMP_PREAMBLE_PREFIXES)
    )
    return PUBLIC_QUALIFIER.sub("", "\n".join(statements))


async def create_schema_tables(connection: AsyncConnection, ddl: str) -> None:
    """Execute the migrated schema DDL in the caller's transaction and search path.

    The psycopg simple-query protocol permits a complete ordered DDL batch.
    Explicitly disabling preparation keeps repeated calls valid; server-prepared
    statements accept only a single command. The SQLAlchemy connection retains
    ownership of commit, rollback and its pooled driver connection.
    """
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    if not isinstance(driver, PsycopgAsyncConnection):
        raise TypeError("Test schema batching requires the psycopg async driver")
    async with driver.cursor() as cursor:
        await cursor.execute(ddl, prepare=False)


async def read_schema_catalog(
    connection: AsyncConnection, schema: str
) -> tuple[tuple[tuple[object, ...], ...], ...]:
    """Describe every table, column, constraint, index, trigger and function."""
    catalog = []
    for query in CATALOG_QUERIES:
        rows = await connection.execute(text(query), {"schema": schema})
        catalog.append(tuple(tuple(row) for row in rows))
    return tuple(catalog)


class ReusableCommittedSchema:
    """One private schema per test process, emptied between committed tests.

    Building the full schema costs far more than emptying it, so the schema is
    built on first use and then reset after each test: rows are deleted with
    triggers suspended and serial sequences restart at one. A test that alters
    the schema itself (DDL or a trigger left disabled) changes the catalog, so
    the reset rebuilds the schema from the migrated DDL instead.
    """

    def __init__(self, ddl: str) -> None:
        self.name = f"committed_test_{uuid.uuid4().hex}"
        self._ddl = ddl
        self._catalog: tuple[tuple[tuple[object, ...], ...], ...] | None = None
        self._reset_sql = ""

    async def prepare(self, engine: AsyncEngine) -> None:
        """Build the schema the first time a committed test needs it."""
        if self._catalog is None:
            async with engine.begin() as connection:
                await self._build(connection)

    async def reset(self, engine: AsyncEngine) -> None:
        """Return the schema to its freshly built state after a test."""
        async with engine.begin() as connection:
            # Fail instead of hanging when a test leaks a lock-holding connection.
            await connection.execute(text("SET LOCAL lock_timeout = '10s'"))
            # Catalog text qualifies names by search_path; match the build's path.
            await connection.execute(
                text(f'SET LOCAL search_path TO "{self.name}", public')
            )
            if await read_schema_catalog(connection, self.name) != self._catalog:
                await connection.execute(text(f'DROP SCHEMA "{self.name}" CASCADE'))
                await self._build(connection)
                return
            # Replica role skips immutability guards and FK checks while emptying.
            await connection.execute(
                text("SET LOCAL session_replication_role = replica")
            )
            await connection.execute(text(self._reset_sql))

    async def _build(self, connection: AsyncConnection) -> None:
        await connection.execute(text(f'CREATE SCHEMA "{self.name}"'))
        await connection.execute(
            text(f'SET LOCAL search_path TO "{self.name}", public')
        )
        await create_schema_tables(connection, self._ddl)
        self._catalog = await read_schema_catalog(connection, self.name)
        tables = await connection.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = :schema"),
            {"schema": self.name},
        )
        sequences = await connection.scalars(
            text("SELECT sequencename FROM pg_sequences WHERE schemaname = :schema"),
            {"schema": self.name},
        )
        statements = [f'DELETE FROM "{self.name}"."{table}"' for table in tables]
        restarts = [
            f'setval(\'"{self.name}"."{sequence}"\', 1, false)'
            for sequence in sequences
        ]
        if restarts:
            statements.append(f"SELECT {', '.join(restarts)}")
        self._reset_sql = "; ".join(statements)
