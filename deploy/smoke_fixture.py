"""Synthetic records for the disposable container smoke; never a public API."""

import argparse
import asyncio
from contextlib import closing
import json

from botocore.session import get_session
from redis.asyncio import Redis
from sqlalchemy import select

from app.config.settings import settings
from app.services.accounts import provision_trial_user
from database.accounts.models import UserTable
from database.research_jobs.models import ResearchJob, Status
from database.session import async_session_factory

OBJECT_KEY = "deployment-smoke/persistence.txt"
OBJECT_BODY = b"synthetic deployment persistence check"
REDIS_KEY = "deployment-smoke:persistence"


def storage_fixture(*, seed: bool) -> None:
    """Write or check a synthetic object in this smoke's private storage volume."""
    with closing(
        get_session().create_client(
            "s3",
            endpoint_url=settings.storage_endpoint,
            aws_access_key_id=settings.storage_key,
            aws_secret_access_key=settings.storage_secret.get_secret_value(),
            use_ssl=settings.storage_use_ssl,
        )
    ) as client:
        if seed:
            client.put_object(
                Bucket=settings.storage_bucket, Key=OBJECT_KEY, Body=OBJECT_BODY
            )
        else:
            response = client.get_object(Bucket=settings.storage_bucket, Key=OBJECT_KEY)
            if response["Body"].read() != OBJECT_BODY:
                raise RuntimeError("Object storage lost the synthetic object")


async def main(*, seed: bool) -> None:
    """Create two isolated accounts, or check durable supporting-service state."""
    if seed:
        accounts = []
        async with async_session_factory() as db:
            for ticker in ("OWNED", "OTHER"):
                credentials = await provision_trial_user(db)
                user = await db.scalar(
                    select(UserTable).where(UserTable.username == credentials.username)
                )
                if user is None:
                    raise RuntimeError("Synthetic account provisioning failed")
                job = ResearchJob(user_id=user.id, ticker=ticker, status=Status.FAILED)
                db.add(job)
                await db.commit()
                accounts.append(
                    {
                        "username": credentials.username,
                        "password": credentials.temporary_password,
                        "job_id": str(job.id),
                    }
                )
        async with Redis.from_url(settings.broker_url) as redis:
            await redis.set(REDIS_KEY, "preserved", ex=3600)
        await asyncio.to_thread(storage_fixture, seed=True)
        print(json.dumps(accounts))
    else:
        async with Redis.from_url(settings.broker_url) as redis:
            if await redis.get(REDIS_KEY) != b"preserved":
                raise RuntimeError("Redis lost the synthetic persistent key")
        await asyncio.to_thread(storage_fixture, seed=False)
        print("Redis and object storage preserved")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", action="store_true")
    asyncio.run(main(seed=parser.parse_args().seed))
