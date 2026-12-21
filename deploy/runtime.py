"""Container prerequisites and readiness checks; no provider calls or job charges."""

import argparse
import asyncio
from contextlib import closing
from uuid import uuid4

import httpx
from botocore.session import get_session
from redis.asyncio import Redis
from sqlalchemy import text

from app.config.settings import settings
from database.session import _engine


def validate_policies() -> None:
    """Fail before service startup if the supplied historical catalog is invalid."""
    # Policy loading imports retrieval machinery; periodic health stays lightweight.
    from app.services.research_jobs.sec_evidence.retrieval_configuration import (
        load_retrieval_configuration,
    )

    load_retrieval_configuration()


def initialise_bucket() -> None:
    """Create the configured bucket, preserving an existing bucket and its data."""
    with closing(
        get_session().create_client(
            "s3",
            endpoint_url=settings.storage_endpoint,
            aws_access_key_id=settings.storage_key,
            aws_secret_access_key=settings.storage_secret.get_secret_value(),
            use_ssl=settings.storage_use_ssl,
        )
    ) as client:
        # A name collision owned by another account must fail rather than be hidden.
        try:
            client.create_bucket(Bucket=settings.storage_bucket)
        except client.exceptions.BucketAlreadyOwnedByYou:
            pass
        client.head_bucket(Bucket=settings.storage_bucket)


async def check_dependencies() -> None:
    """Check schema, queue, admission persistence and storage without running analysis."""
    async with _engine.connect() as connection:
        await connection.execute(text("SELECT version_num FROM alembic_version"))
        await connection.execute(text('SELECT 1 FROM "user" LIMIT 1'))
    async with Redis.from_url(settings.broker_url) as redis:
        await redis.execute_command("PING")
    capacity_url = settings.question_provider_capacity_redis_url or settings.broker_url
    async with Redis.from_url(capacity_url) as redis:
        persistence = await redis.config_get(
            "appendonly", "appendfsync", "maxmemory-policy"
        )
        if persistence != {
            "appendonly": "yes",
            "appendfsync": "always",
            "maxmemory-policy": "noeviction",
        }:
            raise RuntimeError("Provider-capacity Redis needs AOF/always/noeviction")
    await asyncio.to_thread(check_bucket)


def check_bucket() -> None:
    """Check bucket access without modifying existing objects."""
    with closing(
        get_session().create_client(
            "s3",
            endpoint_url=settings.storage_endpoint,
            aws_access_key_id=settings.storage_key,
            aws_secret_access_key=settings.storage_secret.get_secret_value(),
            use_ssl=settings.storage_use_ssl,
        )
    ) as client:
        client.head_bucket(Bucket=settings.storage_bucket)


async def check_api() -> None:
    """Check the listening API and its durable dependencies."""
    await check_dependencies()
    async with httpx.AsyncClient() as client:
        response = await client.get("http://127.0.0.1:8000/openapi.json", timeout=5)
        response.raise_for_status()


async def check_worker() -> None:
    """Require an actual queue round trip through a running Taskiq worker."""
    # Only the explicit execution probe needs the full registered task pipeline.
    from app.task_queue.worker import broker, readiness_probe
    from app.task_queue.broker import READINESS_TASK_ID_PREFIX

    await check_dependencies()
    await broker.startup()
    try:
        task = (
            await readiness_probe.kicker()
            .with_task_id(f"{READINESS_TASK_ID_PREFIX}{uuid4()}")
            .kiq()
        )
        result = await task.wait_result(timeout=10)
        async with Redis.from_url(settings.broker_url) as redis:
            await redis.delete(task.task_id)
        if result.is_err or result.return_value != "ready":
            raise RuntimeError("Worker readiness probe did not complete successfully")
    finally:
        await broker.shutdown()


def main() -> None:
    """Run one deployment operation, failing the container on an unmet prerequisite."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation", choices=["policies", "bucket", "api", "worker", "dependencies"]
    )
    operation = parser.parse_args().operation
    if operation == "policies":
        validate_policies()
    elif operation == "bucket":
        initialise_bucket()
    elif operation == "dependencies":
        asyncio.run(check_dependencies())
    else:
        asyncio.run(check_api() if operation == "api" else check_worker())


if __name__ == "__main__":
    main()
