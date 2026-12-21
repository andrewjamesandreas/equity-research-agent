"""Private test schemas replay the migrated PostgreSQL catalog and its guards."""

import re
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.documents.models import SecRetrievalConfiguration
from schema_setup import (
    MIGRATED_SCHEMA,
    ReusableCommittedSchema,
    create_schema_tables,
    read_schema_catalog,
)


# pg_dump deparses `col IN ('a', 'b')` on a varchar column as
# ANY ((ARRAY['a'::character varying])::text[]); replaying that text stores the
# equivalent ANY (ARRAY[('a'::character varying)::text]). Both become one form.
_ARRAY_CAST = re.compile(r"ANY \(\((ARRAY\[[^\]]*\])\)::text\[\]\)")
_ELEMENT_CAST = re.compile(r"\(('[^']*'::character varying)\)::text")


def _comparable(value: object, qualifier: re.Pattern[str]) -> object:
    if not isinstance(value, str):
        return value
    value = _ELEMENT_CAST.sub(r"\1", qualifier.sub("", value))
    return _ARRAY_CAST.sub(r"ANY (\1)", value)


async def _comparable_catalog(connection, schema):
    """Read a schema's catalog without its own qualifier or deparse variants."""
    qualifier = re.compile(rf"\b{re.escape(schema)}\.")
    catalog = await read_schema_catalog(connection, schema)
    return [
        tuple(tuple(_comparable(value, qualifier) for value in row) for row in rows)
        for rows in catalog
    ]


async def test_replayed_schema_matches_the_migrated_catalog(
    get_engine, committed_schema_ddl
):
    schema = f"ddl_check_{uuid4().hex}"
    try:
        async with get_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(
                text(f'SET LOCAL search_path TO "{schema}", public')
            )
            await create_schema_tables(connection, committed_schema_ddl)
        async with get_engine.connect() as connection:
            migrated = await _comparable_catalog(connection, MIGRATED_SCHEMA)
            replayed = await _comparable_catalog(connection, schema)

        assert replayed == migrated
        assert replayed[4]  # Triggers must exist and remain enabled.
        assert all(row[2] == "O" for row in replayed[4])
        assert replayed[5]  # Retain the trigger functions as well.
    finally:
        async with get_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_batched_committed_schema_keeps_visibility_and_immutability(
    get_session, sec_retrieval_configuration
):
    engine = get_session.bind.engine
    registered = await SecRetrievalConfigurationRepository(get_session).register(
        sec_retrieval_configuration, owner_user_id=None
    )
    async with AsyncSession(engine) as observer:
        assert await observer.get(SecRetrievalConfiguration, registered.id) is None
    await get_session.commit()
    async with AsyncSession(engine) as observer:
        assert await observer.get(SecRetrievalConfiguration, registered.id) is not None
        with pytest.raises(DBAPIError, match="immutable"):
            await observer.execute(
                update(SecRetrievalConfiguration)
                .where(SecRetrievalConfiguration.id == registered.id)
                .values(version="forged")
            )
        await observer.rollback()


async def test_reused_committed_schema_empties_data_in_place_and_rebuilds_altered_ddl(
    get_engine, committed_schema_ddl
):
    schema = ReusableCommittedSchema(committed_schema_ddl)
    await schema.prepare(get_engine)
    namespace_query = text("SELECT oid FROM pg_namespace WHERE nspname = :s")
    disabled_triggers_query = text(
        "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal "
        "AND tgrelid = 'research_job'::regclass AND tgenabled = 'D'"
    )
    try:
        async with get_engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schema.name}"'))
            original_namespace = await connection.scalar(
                namespace_query, {"s": schema.name}
            )
            await connection.execute(
                text(
                    'INSERT INTO "user" (id, username, email, hashed_password, '
                    "must_change_password, is_account_active) "
                    "VALUES (gen_random_uuid(), 'u', 'u@example.com', 'h', true, true)"
                )
            )
            sequence = await connection.scalar(
                text("SELECT sequencename FROM pg_sequences WHERE schemaname = :s"),
                {"s": schema.name},
            )
            await connection.execute(text(f"SELECT nextval('{sequence}')"))

        await schema.reset(get_engine)

        async with get_engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schema.name}"'))
            assert await connection.scalar(text('SELECT count(*) FROM "user"')) == 0
            assert await connection.scalar(text(f"SELECT nextval('{sequence}')")) == 1
            assert (
                await connection.scalar(namespace_query, {"s": schema.name})
                == original_namespace
            )
            await connection.execute(
                text("ALTER TABLE research_job DISABLE TRIGGER USER")
            )

        await schema.reset(get_engine)

        async with get_engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schema.name}"'))
            assert await connection.scalar(disabled_triggers_query) == 0
    finally:
        async with get_engine.begin() as connection:
            await connection.execute(
                text(f'DROP SCHEMA IF EXISTS "{schema.name}" CASCADE')
            )
