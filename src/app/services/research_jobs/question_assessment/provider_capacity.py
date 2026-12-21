"""Atomic provider admission shared by Question Assessment workers through Redis."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from time import perf_counter
from uuid import uuid4
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config.settings import settings
from app.domain.contract_types import NonBlankText

logger = logging.getLogger(__name__)


class ProviderCapacityPolicy(BaseModel):
    """Operational provider allocation, independent of immutable batch budgets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: NonBlankText
    scope: NonBlankText
    requests_per_minute: int = Field(gt=0, strict=True)
    tokens_per_minute: int = Field(gt=0, strict=True)
    enforcement: Literal["redis_atomic_fixed_window"] = "redis_atomic_fixed_window"


@dataclass(slots=True)
class ProviderCapacityReservation:
    """One dispatch; the outer reservation scope owns eventual settlement."""

    _capacity: "RedisQuestionProviderCapacity"
    _reservation_id: str
    _wait_ms: float = 0
    _dispatch_started: bool = False
    _dispatched: bool = False
    _actual_tokens: int | None = None
    _closed: bool = False

    @property
    def wait_ms(self) -> float:
        """Cumulative time spent obtaining and revalidating shared admission."""
        return self._wait_ms

    @asynccontextmanager
    async def dispatch(
        self, *, input_tokens: int, output_tokens: int
    ) -> AsyncIterator[None]:
        """Revalidate the final allowance before the permit's only provider call.

        Args:
            input_tokens: Nonnegative request input estimate.
            output_tokens: Positive final output allowance after batch reservation.

        Raises:
            RuntimeError: The reservation is closed or dispatch was already started.
            ValueError: The allowance is invalid or exceeds the provider allocation.
            ProviderCapacityUnavailable: Shared admission cannot be verified.
        """
        if self._closed or self._dispatch_started:
            raise RuntimeError("Reservation is closed or already used for dispatch")
        tokens = self._capacity._validate_allowance(input_tokens, output_tokens)
        self._dispatch_started = True
        started = perf_counter()
        try:
            await self._capacity._admit(self._reservation_id, tokens)
        finally:
            self._wait_ms += (perf_counter() - started) * 1000
        self._dispatched = True
        yield

    def record_usage(self, *, tokens: int) -> None:
        """Record conservative usage locally; settlement waits for reserve exit.

        Args:
            tokens: Accounted usage, retaining allowance for unreported dimensions.

        Raises:
            RuntimeError: The reservation is undispatched or closed.
            ValueError: The token amount is negative.
        """
        if self._closed or not self._dispatched:
            raise RuntimeError("Usage requires a dispatched, open reservation")
        if tokens < 0:
            raise ValueError("Provider usage must be nonnegative")
        self._actual_tokens = tokens


class ProviderCapacityUnavailable(RuntimeError):
    """Shared admission could not be verified; dispatch must fail closed."""


# The rate window expires independently of the waiting order. All three keys
# share a Redis Cluster hash slot, so admission and cancellation stay atomic.
_RESERVE = """
local key, queue, leases = KEYS[1], KEYS[2], KEYS[3]
local rpm = tonumber(ARGV[1])
local tpm = tonumber(ARGV[2])
local tokens = tonumber(ARGV[3])
local id = ARGV[4]
local window_open = redis.call('EXISTS', key) == 1
if window_open then
    if tonumber(redis.call('HGET', key, 'rpm')) ~= rpm or
       tonumber(redis.call('HGET', key, 'tpm')) ~= tpm then
        return -1
    end
    -- Revalidation and transport retries reuse an already charged place.
    if redis.call('HEXISTS', key, id) == 1 then return 0 end
end

local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local lease_ms = 30000
for _, expired in ipairs(redis.call('ZRANGEBYSCORE', leases, '-inf', now)) do
    redis.call('ZREM', queue, expired)
    redis.call('ZREM', leases, expired)
end
local head = redis.call('ZRANGE', queue, 0, 0)[1]
local requests = tonumber(redis.call('HGET', key, 'requests')) or 0
local used = tonumber(redis.call('HGET', key, 'tokens')) or 0
if (head and head ~= id) or requests + 1 > rpm or used + tokens > tpm then
    local expires = tonumber(redis.call('ZSCORE', leases, id))
    if not expires then
        -- Redis serialises arrivals, including those in the same millisecond.
        local tail = redis.call('ZREVRANGE', queue, 0, 0, 'WITHSCORES')
        redis.call('ZADD', queue, (tonumber(tail[2]) or 0) + 1, id)
    end
    -- Polling for spare capacity need only write a heartbeat every ten seconds.
    if not expires or expires - now <= 20000 then
        redis.call('ZADD', leases, now + lease_ms, id)
        redis.call('PEXPIRE', queue, lease_ms)
        redis.call('PEXPIRE', leases, lease_ms)
    end
    return 100
end

if head then
    redis.call('ZREM', queue, id)
    redis.call('ZREM', leases, id)
end
if not window_open then
    redis.call('HSET', key, 'rpm', rpm, 'tpm', tpm, 'requests', 0, 'tokens', 0)
    redis.call('PEXPIRE', key, 60000)
end
redis.call('HINCRBY', key, 'requests', 1)
redis.call('HINCRBY', key, 'tokens', tokens)
redis.call('HSET', key, id, tokens)
return 0
"""

_SETTLE = """
local key = KEYS[1]
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
local reserved = redis.call('HGET', key, ARGV[1])
if not reserved then return 0 end
redis.call('HDEL', key, ARGV[1])
if ARGV[2] == 'release' then
    redis.call('HINCRBY', key, 'requests', -1)
    redis.call('HINCRBY', key, 'tokens', -tonumber(reserved))
elseif ARGV[2] ~= 'unknown' then
    redis.call('HINCRBY', key, 'tokens', tonumber(ARGV[2]) - tonumber(reserved))
end
return 1
"""


class RedisQuestionProviderCapacity:
    """Reserve request and maximum token usage before every gateway attempt.

    All clients for a provider allocation use the same Redis URL and scope.
    A full allocation waits without holding a permit. Only undispatched permits
    are refunded; ambiguous failures consume rate capacity until window expiry.
    """

    def __init__(self, client: Redis, policy: ProviderCapacityPolicy) -> None:
        self._client = client
        self.policy = policy
        scope_digest = sha256(policy.scope.encode()).hexdigest()
        window = f"question-provider-capacity:{{{scope_digest}}}"
        self._keys = (window, f"{window}:queue", f"{window}:leases")

    @asynccontextmanager
    async def reserve(
        self, *, input_tokens: int, output_tokens: int
    ) -> AsyncIterator[ProviderCapacityReservation]:
        tokens = self._validate_allowance(input_tokens, output_tokens)
        permit = ProviderCapacityReservation(
            _capacity=self, _reservation_id=str(uuid4())
        )
        started = perf_counter()
        try:
            await self._admit(permit._reservation_id, tokens)
            permit._wait_ms = (perf_counter() - started) * 1000
            yield permit
        finally:
            permit._closed = True
            # Redis may have admitted the request before cancellation interrupted
            # its reply. Cleanup covers acquisition, using the already-known ID.
            cleanup = asyncio.create_task(self._settle(permit))
            interrupted = None
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError as error:
                    interrupted = error
            cleanup.result()
            if interrupted is not None:
                raise interrupted

    def _validate_allowance(self, input_tokens: int, output_tokens: int) -> int:
        """Return the complete token allowance after validating rate bounds."""
        tokens = input_tokens + output_tokens
        if input_tokens < 0 or output_tokens < 1:
            raise ValueError(
                "Provider admission requires nonnegative input and positive output"
            )
        if tokens > self.policy.tokens_per_minute:
            raise ValueError(
                "Complete question request and output allowance exceed the shared "
                "provider token rate allocation; evidence was not truncated."
            )
        return tokens

    async def _admit(self, reservation_id: str, tokens: int) -> None:
        while True:
            result = await self._eval(
                _RESERVE,
                self.policy.requests_per_minute,
                self.policy.tokens_per_minute,
                tokens,
                reservation_id,
            )
            if result == -1:
                raise ProviderCapacityUnavailable(
                    "Workers disagree on shared provider rate settings."
                )
            if result == 0:
                return
            await asyncio.sleep(result / 1000)

    async def _settle(self, permit: ProviderCapacityReservation) -> None:
        if not permit._dispatched:
            settlement = "release"
        elif permit._actual_tokens is None:
            settlement = "unknown"
        else:
            settlement = str(permit._actual_tokens)
        try:
            await self._eval(_SETTLE, permit._reservation_id, settlement)
        except ProviderCapacityUnavailable:
            # Retaining the original allowance is conservative. The Redis TTL
            # bounds it even if this worker never returns.
            logger.warning(
                "Provider capacity settlement failed; allowance retained until window expiry"
            )

    async def _eval(self, script: str, *arguments: str | int) -> int:
        try:
            result = await self._client.execute_command(
                "EVAL", script, len(self._keys), *self._keys, *arguments
            )
        except RedisError as error:
            logger.exception("Redis command failed during shared provider rate control")
            raise ProviderCapacityUnavailable(
                "Shared provider rate control is unavailable; no new attempt is permitted."
            ) from error
        if not isinstance(result, int):
            raise ProviderCapacityUnavailable(
                "Shared provider admission returned invalid state."
            )
        return result


def configured_provider_capacity_policy() -> ProviderCapacityPolicy:
    """Return the shared provider allocation set in runtime settings.

    Raises:
        ValueError: The configured allocation is invalid.
    """
    return ProviderCapacityPolicy(
        policy_id=settings.question_provider_capacity_policy_id,
        scope=settings.question_provider_capacity_scope,
        requests_per_minute=settings.question_provider_requests_per_minute,
        tokens_per_minute=settings.question_provider_tokens_per_minute,
    )


def provider_capacity_from_settings(
    policy: ProviderCapacityPolicy | None = None,
) -> tuple[Redis, RedisQuestionProviderCapacity]:
    """Return an unopened Redis client and shared admission for one allocation.

    Args:
        policy: An allocation already read with
            ``configured_provider_capacity_policy``; defaults to a fresh read.

    Raises:
        ValueError: The configured allocation or Redis URL is invalid.
    """
    if policy is None:
        policy = configured_provider_capacity_policy()
    client = Redis.from_url(
        settings.question_provider_capacity_redis_url or settings.broker_url,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    return client, RedisQuestionProviderCapacity(client, policy)
