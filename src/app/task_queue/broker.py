"""Define the task queue broker"""

from collections.abc import AsyncGenerator

from redis.asyncio import Redis
from redis.typing import KeyT, StreamIdT
from taskiq_redis import RedisAsyncResultBackend, RedisStreamBroker
from taskiq import AckableMessage, TaskiqResult
from app.config.settings import settings
from app.services.documents.regulatory_filings.policies import (
    SEC_PARSER_RELEASES,
)

READINESS_TASK_ID_PREFIX = "deployment-readiness:"
READINESS_RESULT_TTL_SECONDS = 60


class ProbeAwareResultBackend(RedisAsyncResultBackend[object]):
    """Expire probe results atomically, including results saved after caller timeout."""

    def __init__(self, redis_url: str) -> None:
        super().__init__(redis_url=redis_url)
        self.probe_results = RedisAsyncResultBackend[object](
            redis_url=redis_url, result_ex_time=READINESS_RESULT_TTL_SECONDS
        )

    async def set_result(self, task_id: str, result: TaskiqResult[object]) -> None:
        """Preserve ordinary task retention while bounding readiness results."""
        if task_id.startswith(READINESS_TASK_ID_PREFIX):
            await self.probe_results.set_result(task_id, result)
        else:
            await super().set_result(task_id, result)

    async def shutdown(self) -> None:
        """Close both Redis pools with the broker's normal lifecycle."""
        try:
            await self.probe_results.shutdown()
        finally:
            await super().shutdown()


result_backend = ProbeAwareResultBackend(redis_url=settings.broker_url)

# Workers can drain deliveries submitted by earlier compatible images. An old
# worker never subscribes to a future producer's stream, even on a cache hit.
_parser_streams = [
    f"taskiq:sec_document:{release.version}"
    for release in SEC_PARSER_RELEASES
    if release.fenced
]


class ParserStreamBroker(RedisStreamBroker):
    """Recover abandoned deliveries without holding a lock across a Taskiq yield."""

    async def listen(self) -> AsyncGenerator[AckableMessage, None]:
        streams: dict[KeyT, StreamIdT] = {
            self.queue_name: ">",
            **self.additional_streams,
        }
        cursors = dict.fromkeys((self.queue_name, *self.additional_streams), "0-0")
        async with Redis(connection_pool=self.connection_pool) as client:
            while True:
                recovered = []
                for stream in cursors:
                    # XAUTOCLAIM atomically transfers idle messages and resets their idle time.
                    cursor, messages, *_ = await client.xautoclaim(
                        stream,
                        self.consumer_group_name,
                        self.consumer_name,
                        min_idle_time=self.idle_timeout,
                        start_id=cursors[stream],
                        count=self.unacknowledged_batch_size,
                    )
                    cursors[stream] = cursor
                    if messages:
                        recovered.append((stream, messages))
                fresh = await client.xreadgroup(
                    self.consumer_group_name,
                    self.consumer_name,
                    streams,
                    count=self.count,
                    block=None if recovered else self.block,
                )
                for stream, messages in [*recovered, *fresh]:
                    for message_id, fields in messages:
                        yield AckableMessage(
                            data=fields[b"data"],
                            ack=self._ack_generator(id=message_id, queue_name=stream),
                        )


def parser_compatible_broker(redis_url: str) -> RedisStreamBroker:
    """Publish to this image's stream and drain compatible earlier deliveries."""
    return ParserStreamBroker(
        url=redis_url,
        queue_name=_parser_streams[-1],
        additional_streams={
            stream: ">" for stream in ("taskiq", *_parser_streams[:-1])
        },
        # The API can enqueue before the first compatible worker creates its group.
        consumer_id="0",
    )


broker = parser_compatible_broker(settings.broker_url).with_result_backend(
    result_backend
)
