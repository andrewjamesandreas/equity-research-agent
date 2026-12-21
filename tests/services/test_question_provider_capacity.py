"""Shared provider capacity through independent Redis clients."""

import asyncio
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
import pytest
from redis.asyncio import Redis
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.services.research_jobs.question_assessment.provider_capacity import (
    ProviderCapacityPolicy,
    RedisQuestionProviderCapacity,
    ProviderCapacityUnavailable,
)


class FirstAdmissionReply(FakeRedis):
    """Expose the first Redis decision so tests can control worker polling order."""

    def __init__(self, server, *, paused=False):
        super().__init__(server=server)
        self.checked = asyncio.Event()
        self.resume = asyncio.Event()
        if not paused:
            self.resume.set()

    async def execute_command(self, *args, **kwargs):
        result = await super().execute_command(*args, **kwargs)
        if args[0] == "EVAL" and not self.checked.is_set():
            self.checked.set()
            await self.resume.wait()
        return result


@pytest.mark.parametrize(
    "new_window", [False, True], ids=["same-window", "next-window"]
)
async def test_older_waiter_gets_capacity_before_a_newer_request_that_fits(
    monkeypatch, new_window
):
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="fifo",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    clock = time.time()
    monkeypatch.setattr(time, "time", lambda: clock)
    admissions = []

    async def request(client, tokens):
        capacity = RedisQuestionProviderCapacity(client, policy)
        async with capacity.reserve(input_tokens=tokens, output_tokens=1) as permit:
            admissions.append(tokens)
            async with permit.dispatch(input_tokens=tokens, output_tokens=1):
                permit.record_usage(tokens=1)

    async with (
        FakeRedis(server=server) as holder,
        FirstAdmissionReply(server, paused=True) as older,
        FirstAdmissionReply(server) as newer,
        asyncio.timeout(3),
        asyncio.TaskGroup() as tasks,
    ):
        capacity = RedisQuestionProviderCapacity(holder, policy)
        async with capacity.reserve(input_tokens=69, output_tokens=1) as held:
            clock += 55
            tasks.create_task(request(older, 79))
            await older.checked.wait()
            if new_window:
                clock += 6
            tasks.create_task(request(newer, 19))
            await newer.checked.wait()
            assert admissions == []
            if not new_window:
                async with held.dispatch(input_tokens=69, output_tokens=1):
                    held.record_usage(tokens=1)
        older.resume.set()

    assert admissions == [79, 19]


@pytest.mark.parametrize("cancel_head", [True, False], ids=["cancelled", "abandoned"])
async def test_next_waiter_can_use_spare_capacity_when_oldest_waiter_leaves(
    monkeypatch, cancel_head
):
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="fifo",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    clock = time.time()
    monkeypatch.setattr(time, "time", lambda: clock)

    async def request(client, tokens):
        capacity = RedisQuestionProviderCapacity(client, policy)
        async with capacity.reserve(input_tokens=tokens, output_tokens=1) as permit:
            async with permit.dispatch(input_tokens=tokens, output_tokens=1):
                return tokens

    async with (
        FakeRedis(server=server) as holder,
        FirstAdmissionReply(server, paused=True) as older,
        FirstAdmissionReply(server) as newer,
        asyncio.timeout(3),
        RedisQuestionProviderCapacity(holder, policy).reserve(
            input_tokens=69, output_tokens=1
        ),
        asyncio.TaskGroup() as tasks,
    ):
        head = tasks.create_task(request(older, 79))
        await older.checked.wait()
        clock += 20
        next_waiter = tasks.create_task(request(newer, 19))
        await newer.checked.wait()
        if cancel_head:
            head.cancel()
            with pytest.raises(asyncio.CancelledError):
                await head
        else:
            # Only the stopped worker's 30-second queue lease expires.
            clock += 11
        assert await next_waiter == 19
        head.cancel()


async def test_workers_share_token_capacity_and_success_releases_unused_tokens():
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="shared-provider",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    async with FakeRedis(server=server) as first, FakeRedis(server=server) as second:
        worker_one = RedisQuestionProviderCapacity(first, policy)
        worker_two = RedisQuestionProviderCapacity(second, policy)
        completed = asyncio.Event()

        async def other_job():
            async with worker_two.reserve(input_tokens=20, output_tokens=40) as permit:
                async with permit.dispatch(input_tokens=20, output_tokens=40):
                    permit.record_usage(tokens=30)
                    completed.set()

        async with worker_one.reserve(input_tokens=20, output_tokens=50) as permit:
            async with permit.dispatch(input_tokens=20, output_tokens=50):
                waiting = asyncio.create_task(other_job())
                try:
                    await asyncio.wait_for(asyncio.shield(completed.wait()), 0.05)
                except TimeoutError:
                    pass
                assert not completed.is_set()
                permit.record_usage(tokens=30)
        await asyncio.wait_for(waiting, 2)
        assert completed.is_set()


async def test_request_limit_counts_retries_and_unknown_usage_until_window_expiry(
    monkeypatch,
):
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="retry-provider",
        requests_per_minute=2,
        tokens_per_minute=100,
    )
    async with FakeRedis(server=server) as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        for _ in range(2):
            async with capacity.reserve(input_tokens=10, output_tokens=20) as permit:
                async with permit.dispatch(input_tokens=10, output_tokens=20):
                    pass
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                async with capacity.reserve(input_tokens=10, output_tokens=20):
                    pytest.fail("A retry must not bypass shared request capacity")
        later = time.time() + 61
        monkeypatch.setattr(time, "time", lambda: later)
        async with capacity.reserve(input_tokens=10, output_tokens=20) as permit:
            async with permit.dispatch(input_tokens=10, output_tokens=20):
                permit.record_usage(tokens=15)


async def test_cancelled_waiter_has_no_reservation_and_other_job_can_finish():
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="cancel-provider",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    admission_waiting = asyncio.Event()

    class ObservedRedis(FakeRedis):
        async def execute_command(self, *args, **kwargs):
            result = await super().execute_command(*args, **kwargs)
            if args[0] == "EVAL" and isinstance(result, int) and result > 1:
                admission_waiting.set()
            return result

    async with FakeRedis(server=server) as one, ObservedRedis(server=server) as two:
        first = RedisQuestionProviderCapacity(one, policy)
        second = RedisQuestionProviderCapacity(two, policy)

        async def waiting_job():
            async with second.reserve(input_tokens=30, output_tokens=40):
                pytest.fail("Cancelled waiter must not dispatch")

        async with first.reserve(input_tokens=30, output_tokens=40) as permit:
            async with permit.dispatch(input_tokens=30, output_tokens=40):
                waiting = asyncio.create_task(waiting_job())
                await asyncio.wait_for(admission_waiting.wait(), 1)
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                permit.record_usage(tokens=20)
        async with asyncio.timeout(1):
            async with second.reserve(input_tokens=30, output_tokens=40) as permit:
                async with permit.dispatch(input_tokens=30, output_tokens=40):
                    permit.record_usage(tokens=20)


async def test_undispatched_permit_returns_request_and_token_capacity():
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="undispatched",
        requests_per_minute=1,
        tokens_per_minute=100,
    )
    async with FakeRedis() as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        with pytest.raises(RuntimeError, match="batch budget"):
            async with capacity.reserve(input_tokens=40, output_tokens=40):
                raise RuntimeError("batch budget unavailable before dispatch")
        async with asyncio.timeout(1):
            async with capacity.reserve(input_tokens=40, output_tokens=40) as permit:
                async with permit.dispatch(input_tokens=40, output_tokens=40):
                    pass


async def test_permit_rejects_second_dispatch_without_spending_shared_capacity():
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="single-dispatch",
        requests_per_minute=2,
        tokens_per_minute=100,
    )
    provider_calls = 0
    async with FakeRedis() as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        async with capacity.reserve(input_tokens=10, output_tokens=30) as permit:
            async with permit.dispatch(input_tokens=10, output_tokens=30):
                provider_calls += 1
                permit.record_usage(tokens=20)
            with pytest.raises(RuntimeError, match="dispatch"):
                async with permit.dispatch(input_tokens=10, output_tokens=30):
                    provider_calls += 1
        async with asyncio.timeout(1):
            async with capacity.reserve(input_tokens=30, output_tokens=50) as permit:
                async with permit.dispatch(input_tokens=30, output_tokens=50):
                    provider_calls += 1
        assert provider_calls == 2


async def test_usage_requires_open_dispatch_and_does_not_settle_early():
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="usage-lifecycle",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    async with FakeRedis() as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        async with capacity.reserve(input_tokens=20, output_tokens=50) as permit:
            with pytest.raises(RuntimeError, match="dispatched"):
                permit.record_usage(tokens=0)
            async with permit.dispatch(input_tokens=20, output_tokens=50):
                with pytest.raises(ValueError, match="nonnegative"):
                    permit.record_usage(tokens=-1)
                permit.record_usage(tokens=30)
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.05):
                        async with capacity.reserve(input_tokens=20, output_tokens=40):
                            pytest.fail(
                                "Recording usage must not settle capacity early"
                            )
        with pytest.raises(RuntimeError, match="open"):
            permit.record_usage(tokens=0)
        with pytest.raises(RuntimeError, match="closed"):
            async with permit.dispatch(input_tokens=20, output_tokens=50):
                pytest.fail("Closed reservations cannot dispatch")
        async with asyncio.timeout(1):
            async with capacity.reserve(input_tokens=20, output_tokens=50):
                pass


async def test_unavailable_redis_and_inconsistent_worker_limits_fail_closed():
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="fail-closed",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    async with FakeRedis(server=server) as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        async with capacity.reserve(input_tokens=10, output_tokens=10) as permit:
            async with permit.dispatch(input_tokens=10, output_tokens=10):
                pass
        incompatible = RedisQuestionProviderCapacity(
            client, policy.model_copy(update={"requests_per_minute": 20})
        )
        with pytest.raises(ProviderCapacityUnavailable, match="disagree"):
            async with incompatible.reserve(input_tokens=10, output_tokens=10):
                pytest.fail("Incompatible workers must not dispatch")
        server.connected = False
        with pytest.raises(ProviderCapacityUnavailable, match="unavailable"):
            async with capacity.reserve(input_tokens=10, output_tokens=10):
                pytest.fail("Unavailable rate control must not dispatch")


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_settlement_outage_preserves_failure_of_dispatched_request(failure):
    server = FakeServer()
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="cleanup",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    async with FakeRedis(server=server) as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        with pytest.raises(failure):
            async with capacity.reserve(input_tokens=10, output_tokens=10) as permit:
                async with permit.dispatch(input_tokens=10, output_tokens=10):
                    server.connected = False
                    raise failure("Provider request interrupted")


@pytest.mark.parametrize("admission_phase", ["reserve", "dispatch"])
@pytest.mark.parametrize("settlement_outage", [False, True])
async def test_cancellation_after_redis_admission_preserves_cleanup_policy(
    monkeypatch, admission_phase, settlement_outage
):
    server = FakeServer()
    admitted = asyncio.Event()

    class DelayedReplyRedis(FakeRedis):
        admission_count = 0

        async def execute_command(self, *args, **kwargs):
            result = await super().execute_command(*args, **kwargs)
            if args[0] == "EVAL":
                self.admission_count += 1
                if self.admission_count == (1 if admission_phase == "reserve" else 2):
                    admitted.set()
                    await asyncio.Event().wait()
            return result

    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="interrupted-admission",
        requests_per_minute=1,
        tokens_per_minute=100,
    )
    async with DelayedReplyRedis(server=server) as one, FakeRedis(server=server) as two:
        first = RedisQuestionProviderCapacity(one, policy)
        second = RedisQuestionProviderCapacity(two, policy)

        async def interrupted_job():
            async with first.reserve(input_tokens=10, output_tokens=20) as permit:
                async with permit.dispatch(input_tokens=10, output_tokens=20):
                    pytest.fail("Interrupted admission cannot dispatch")

        waiting = asyncio.create_task(interrupted_job())
        await asyncio.wait_for(admitted.wait(), 1)
        if settlement_outage:
            server.connected = False
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        if settlement_outage:
            server.connected = True
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    async with second.reserve(input_tokens=10, output_tokens=20):
                        pytest.fail("A cleanup outage retains allowance until expiry")
            later = time.time() + 61
            monkeypatch.setattr(time, "time", lambda: later)
        async with asyncio.timeout(0.1):
            async with second.reserve(input_tokens=10, output_tokens=20) as permit:
                async with permit.dispatch(input_tokens=10, output_tokens=20):
                    pass


async def test_expired_permit_dispatch_admits_only_the_final_allowance(monkeypatch):
    policy = ProviderCapacityPolicy(
        policy_id="test-policy/v1",
        scope="final-dispatch-allowance",
        requests_per_minute=10,
        tokens_per_minute=100,
    )
    async with FakeRedis() as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        async with capacity.reserve(input_tokens=20, output_tokens=70) as permit:
            later = time.time() + 61
            monkeypatch.setattr(time, "time", lambda: later)
            async with permit.dispatch(input_tokens=20, output_tokens=10):
                async with asyncio.timeout(1):
                    async with capacity.reserve(input_tokens=20, output_tokens=50):
                        pass
                permit.record_usage(tokens=30)
        # Successful settlement preserves the final 30-token usage.
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                async with capacity.reserve(input_tokens=20, output_tokens=51):
                    pytest.fail("Renewed dispatch must retain its known usage")
        async with asyncio.timeout(1):
            async with capacity.reserve(input_tokens=20, output_tokens=50):
                pass


_WORKER_SCRIPT = """
import asyncio
import sys
from redis.asyncio import Redis
from app.services.research_jobs.question_assessment.provider_capacity import (
    ProviderCapacityPolicy, RedisQuestionProviderCapacity,
)

async def main():
    url, scope, role = sys.argv[1:]
    policy = ProviderCapacityPolicy(
        policy_id="process-test/v1", scope=scope,
        requests_per_minute=10, tokens_per_minute=100,
    )
    async with Redis.from_url(url) as client:
        capacity = RedisQuestionProviderCapacity(client, policy)
        print("waiting", flush=True)
        async with capacity.reserve(input_tokens=20, output_tokens=50 if role == "first" else 40) as permit:
            async with permit.dispatch(input_tokens=20, output_tokens=50 if role == "first" else 40):
                print("admitted", flush=True)
                if role == "first":
                    await asyncio.to_thread(sys.stdin.readline)
                permit.record_usage(tokens=30)
    print("completed", flush=True)

asyncio.run(main())
"""


@pytest.mark.integration
async def test_separate_worker_processes_share_real_redis_and_finish_independently():
    """Use a disposable Redis and separate interpreters to verify worker scope."""
    scope = f"process-test-{uuid4()}"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")}
    processes = []
    container = DockerContainer("redis:7.4.12-alpine").with_exposed_ports(6379)
    container.waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
    with container:
        url = f"redis://{container.get_container_host_ip()}:{container.get_exposed_port(6379)}/0"
        try:
            async with Redis.from_url(url, socket_connect_timeout=2) as client:
                await client.ping()
                for role in ("first", "second"):
                    process = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        _WORKER_SCRIPT,
                        url,
                        scope,
                        role,
                        env=env,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    processes.append(process)
                    assert (
                        await asyncio.wait_for(process.stdout.readline(), 5)
                        == b"waiting\n"
                    )
                    if role == "first":
                        assert (
                            await asyncio.wait_for(process.stdout.readline(), 5)
                            == b"admitted\n"
                        )
                first, second = processes
                admitted = asyncio.create_task(second.stdout.readline())
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(admitted), 0.1)
                first.stdin.write(b"complete\n")
                await first.stdin.drain()
                assert await asyncio.wait_for(admitted, 5) == b"admitted\n"
                for process in processes:
                    assert (
                        await asyncio.wait_for(process.stdout.readline(), 5)
                        == b"completed\n"
                    )
                    assert await asyncio.wait_for(process.wait(), 5) == 0
                # Both calls spent 30 tokens; the remaining 40 are available.
                capacity = RedisQuestionProviderCapacity(
                    client,
                    ProviderCapacityPolicy(
                        policy_id="process-test/v1",
                        scope=scope,
                        requests_per_minute=10,
                        tokens_per_minute=100,
                    ),
                )
                async with asyncio.timeout(1):
                    async with capacity.reserve(
                        input_tokens=20, output_tokens=20
                    ) as permit:
                        async with permit.dispatch(input_tokens=20, output_tokens=20):
                            pass
        finally:
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.wait()
