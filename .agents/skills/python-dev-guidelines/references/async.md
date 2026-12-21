# Async Python

Read this reference when writing or reviewing `asyncio`, async HTTP/database code, concurrent tasks, streams, or worker coordination.

## When Async Fits

- Use async for concurrent I/O where the libraries and call path support it.
- Do not make CPU-bound work async; move it to a process, worker, or executor with an explicit capacity limit.
- Do not introduce async into a call path without a concurrency need or compatible boundary.
- Never call blocking I/O or `time.sleep` on the event loop. Use async libraries or isolate blocking work deliberately.

## Structured Concurrency

- Prefer `TaskGroup` on supported Python versions when sibling tasks share a lifetime and failures must be collected/cancelled coherently.
- Use `gather` when its result ordering or failure behavior is explicitly desired and understood.
- Keep references to intentionally backgrounded tasks and define who observes completion and failure.
- Bound fan-out with a semaphore, worker pool, connection pool, or batch limit. Do not spawn one task per unbounded input.

## Cancellation and Timeouts

- Treat cancellation as control flow. Clean up, then propagate it.
- Do not swallow `CancelledError` in broad handlers.
- Put timeouts around the operation whose duration is bounded, and distinguish per-attempt timeout from total deadline.
- Prefer deadline propagation over layers independently resetting full timeouts.
- Make partial effects and idempotency explicit when cancellation can occur after an external write.

## Resources

- Use `async with` for clients, sessions, transactions, locks, and streams.
- Create long-lived connection pools/clients in application lifespan management, not per low-level function or at import time.
- Do not share an async database session across concurrent tasks unless the library explicitly supports it.
- Consume or close response bodies according to client requirements so connections return to the pool.

## Async APIs

- Keep sync and async APIs distinct. Do not hide an event-loop runner inside reusable library code.
- Use `AsyncIterator[T]` for streamed async results and guarantee cleanup on early exit.
- Use `AsyncContextManager[T]` when caller-owned lifecycle is part of the contract.
- Preserve backpressure; do not eagerly materialize an async stream unless the contract requires it.

## Database and Transaction Boundaries

- Scope one session/transaction to one logical unit of work.
- Avoid holding transactions open while waiting on unrelated network I/O.
- Flush when generated database state is needed before commit; commit only at the layer that owns the unit of work.
- Roll back through the session/transaction context on failure.

## Testing and Observability

- Use native async test support and deterministic synchronization primitives.
- Test timeout, cancellation, partial failure, cleanup, and concurrency limits where material.
- Include task/job identity in logs and tracing context without logging sensitive payloads.
- Measure queueing and pool saturation, not only request duration.

## Review Traps

- Blocking SDK call inside `async def`.
- Fire-and-forget task whose exception is never observed.
- Unbounded `gather` over user-sized input.
- Broad exception handler that consumes cancellation.
- One session used concurrently by many tasks.
- Timeout wrapped around only one inner call while the total operation remains unbounded.
- Resource allocated before an await but not released after cancellation.
