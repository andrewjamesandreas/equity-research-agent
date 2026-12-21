"""Finish cleanup work whose callers may be cancelled."""

import asyncio
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FinishedCleanup[T]:
    """A cleanup task after waiting, and the first cancellation absorbed meanwhile.

    The task is done unless ``timed_out`` is true and it ignored cancellation for
    the whole drain; such a task's late result is logged when it arrives.
    """

    task: asyncio.Task[T]
    interrupted: asyncio.CancelledError | None
    timed_out: bool


async def finish_despite_cancellation[T](
    task: asyncio.Task[T],
    *,
    deadline_seconds: float | None = None,
    drain_seconds: float = 0.0,
) -> FinishedCleanup[T]:
    """Await ``task`` through repeated cancellation of the caller.

    Without a deadline the wait ends only when the task does. With one, a task
    still running at the deadline is cancelled and drained for ``drain_seconds``.
    The task's own outcome is not raised; callers read ``task`` and decide how
    to re-raise ``interrupted``.
    """
    loop = asyncio.get_running_loop()
    deadline = None if deadline_seconds is None else loop.time() + deadline_seconds
    interrupted: asyncio.CancelledError | None = None
    while not task.done():
        remaining = None if deadline is None else deadline - loop.time()
        if remaining is not None and remaining <= 0:
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            interrupted = interrupted or exc

    timed_out = not task.done()
    if timed_out:
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=drain_seconds)
        except asyncio.CancelledError as exc:
            interrupted = interrupted or exc
        if not task.done():
            task.add_done_callback(observe_late_result)
    return FinishedCleanup(task, interrupted, timed_out)


def observe_late_result(task: asyncio.Task[object]) -> None:
    """Retrieve and log the outcome of a task its caller stopped waiting for."""
    if task.cancelled():
        return
    if (error := task.exception()) is not None:
        logger.warning(
            "Late cleanup task %s ended with %s", task.get_name(), type(error).__name__
        )
