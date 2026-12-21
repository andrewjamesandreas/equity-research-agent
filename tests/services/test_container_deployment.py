"""Deployment safety without starting containers or calling providers."""

import asyncio
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

from fakeredis.aioredis import FakeRedis
import pytest
from taskiq import TaskiqResult
from taskiq.message import BrokerMessage
from taskiq_redis import RedisStreamBroker
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.task_queue.broker import (
    ProbeAwareResultBackend,
    parser_compatible_broker,
    READINESS_RESULT_TTL_SECONDS,
    READINESS_TASK_ID_PREFIX,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(
    shutil.which("docker") is None, reason="Docker Compose CLI is required"
)
def test_smoke_configuration_ignores_poisoned_ambient_settings(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "container_smoke", ROOT / "deploy/smoke.py"
    )
    assert spec is not None and spec.loader is not None
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    template = ROOT / "deploy/production.conf.example"
    configuration = tmp_path / "synthetic.conf"
    configuration.write_text(template.read_text())
    keys = [
        line.split("=", 1)[0]
        for line in template.read_text().splitlines()
        if line and not line.startswith("#")
    ]
    for key in keys:
        monkeypatch.setenv(key, "poisoned-ambient-value")
    monkeypatch.setenv("STORAGE_ENDPOINT", "https://external.invalid")
    monkeypatch.setenv("COMPOSE_FILE", "/missing/poisoned-compose.yml")
    monkeypatch.setenv("COMPOSE_ENV_FILES", "/missing/poisoned.conf")
    monkeypatch.setenv("COMPOSE_PROFILES", "poisoned")
    completed = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(configuration),
            "-p",
            "safe-config-test",
            "-f",
            str(ROOT / "compose.production.yml"),
            "config",
            "--format",
            "json",
        ],
        env=smoke.docker_client_environment(),
        capture_output=True,
        text=True,
        check=True,
    )
    resolved = json.loads(completed.stdout)
    assert "--workers 1 --max-async-tasks 1" in " ".join(
        resolved["services"]["worker"]["command"]
    )
    local_worker = subprocess.check_output(
        ["just", "--dry-run", "worker"],
        cwd=ROOT,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert "--workers 2 --max-async-tasks 1" in local_worker
    api = resolved["services"]["api"]["environment"]
    assert api["STORAGE_ENDPOINT"] == "http://storage:9000"
    assert api["DATABASE_URL"].endswith("@db:5432/research")
    assert api["BROKER_URL"].endswith("@redis:6379/0")
    assert api["STORAGE_SECRET"] == "replace-storage-secret"
    assert api["LITELLM_BASE_URL"] == "http://litellm:4000"
    assert api["BROWSER_ORIGIN"] == "https://research.example.com"
    assert "poisoned" not in completed.stdout
    assert resolved["name"] == "safe-config-test"
    assert {port["published"] for port in resolved["services"]["web"]["ports"]} == {
        "80",
        "443",
    }


async def test_late_readiness_result_expires_without_changing_analysis_retention():
    async with FakeRedis() as redis:
        backend = ProbeAwareResultBackend("redis://unused")
        # Real Taskiq serialisation and SET expiry use the fake Redis transport only.
        backend.redis_pool = redis.connection_pool
        backend.probe_results.redis_pool = redis.connection_pool
        release = asyncio.Event()
        task_id = f"{READINESS_TASK_ID_PREFIX}late"
        result = TaskiqResult[object](
            is_err=False, return_value="ready", execution_time=0
        )

        async def complete_after_timeout():
            await release.wait()
            await backend.set_result(task_id, result)

        producer = asyncio.create_task(complete_after_timeout())
        try:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0):
                    await asyncio.Event().wait()
            assert await redis.exists(task_id) == 0
            release.set()
            await producer
            assert (await backend.get_result(task_id)).return_value == "ready"
            assert 0 < await redis.ttl(task_id) <= READINESS_RESULT_TTL_SECONDS
            await backend.set_result("ordinary-analysis", result)
            assert await redis.ttl("ordinary-analysis") == -1
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            await backend.shutdown()


@pytest.mark.integration
async def test_compatible_worker_receives_waiting_jobs_and_drains_legacy_stream():
    container = DockerContainer("redis:7.4.12-alpine").with_exposed_ports(6379)
    container.waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
    with container:
        url = f"redis://{container.get_container_host_ip()}:{container.get_exposed_port(6379)}/0"
        old = RedisStreamBroker(url=url)
        current = parser_compatible_broker(url)
        restart = parser_compatible_broker(url)
        # Shorten the crash-recovery lease only inside this test.
        restart.idle_timeout, restart.block = 1, 10
        restart.unacknowledged_lock_timeout = 0.025

        def message(label: str) -> BrokerMessage:
            return BrokerMessage(
                task_id=label, task_name="run", message=label.encode(), labels={}
            )

        await old.startup()
        try:
            await current.kick(message("new"))
            old_listener = old.listen()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(old_listener), 0.2)
            await old.kick(message("legacy"))
            await current.startup()
            listener = current.listen()
            pair = [await asyncio.wait_for(anext(listener), 3) for _ in range(2)]
            by_data = {item.data: item for item in pair}
            assert set(by_data) == {b"new", b"legacy"}
            await by_data[b"legacy"].ack()
            # Crash after receiving the new job, before acknowledgement.
            await listener.aclose()
            await restart.startup()
            restarted = restart.listen()
            recovered = await asyncio.wait_for(anext(restarted), 3)
            assert recovered.data == b"new"
            # Backpressure can suspend this generator beyond Taskiq's reclaim lock TTL.
            await asyncio.sleep(0.05)
            await recovered.ack()
            await current.kick(message("after-recovery"))
            following = await asyncio.wait_for(anext(restarted), 3)
            assert following.data == b"after-recovery"
            await following.ack()
            await restarted.aclose()
        finally:
            await old.shutdown()
            await current.shutdown()
            await restart.shutdown()
