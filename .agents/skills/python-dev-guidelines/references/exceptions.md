# Exception Design

Read this reference for exception hierarchies, architectural translation, retries, HTTP mapping, or background-worker failure behavior.

## Choose the Error Contract

Use a built-in exception when it accurately describes caller misuse or a general failure:

- `ValueError`: valid type, invalid value or precondition;
- `TypeError`: unsupported type or call contract;
- `KeyError`: missing required mapping key;
- `LookupError`: failed lookup without a more precise public type;
- `FileNotFoundError`, `TimeoutError`, `ConnectionError`: corresponding system condition.

Create a domain exception when callers must handle a stable business/application condition without knowing the underlying library.

```python
class FilingError(Exception):
    """Base error for filing operations."""

class FilingNotFoundError(FilingError):
    pass

class FilingIntegrityError(FilingError):
    pass
```

Keep the hierarchy shallow. Add a class because handling differs, not only to label every message.

## Translate at Boundaries

- Let low-level exceptions propagate within the layer that understands them.
- Translate them when crossing into a layer whose callers should not depend on the low-level library.
- Preserve the original cause with `raise ... from exc`.
- Include safe context needed to diagnose the operation, but do not duplicate secrets or entire payloads.
- Do not catch an error merely to rename it without improving abstraction or handling.

```python
try:
    payload = await client.fetch(accession)
except HttpNotFoundError as exc:
    raise FilingNotFoundError(accession) from exc
```

## Recover, Propagate, or Isolate

For each exception handler, choose one responsibility:

- recover with a defined fallback;
- translate to the current abstraction;
- add context and re-raise;
- compensate/clean up and re-raise;
- isolate failure at a process, task, plugin, or request boundary while recording it.

Do not log and suppress by accident. A fallback must be valid for the caller's contract and observable where operationally important.

## Retry Semantics

- Retry only failures likely to be transient and only when the operation is safe to repeat or protected by idempotency.
- Set a maximum attempt count or deadline, bounded backoff, and appropriate jitter.
- Respect server retry guidance such as `Retry-After` when valid.
- Do not retry validation, authorization, not-found, schema, or deterministic integrity failures.
- Preserve the final cause and report attempt context once at the owning boundary.
- Make cancellation and shutdown bypass ordinary retry loops.

## HTTP APIs

- Keep framework HTTP exceptions at the delivery layer.
- Map application/domain errors to documented status codes in one consistent handler or adapter.
- Distinguish invalid request (`400`/`422` according to API policy), unauthenticated (`401`), unauthorized (`403`), not found (`404`), conflict (`409`), and unavailable/transient dependency failure (`502`/`503`/`504`) deliberately.
- Return stable machine-readable error codes if clients branch on failures; do not require clients to parse prose.
- Do not expose internal stack traces or dependency messages to clients.

## Background Workers

- Classify failures as terminal, retryable, or cancellation/shutdown.
- Acknowledge work only according to the queue's delivery contract and after required durable effects.
- Make handlers idempotent when at-least-once delivery is possible.
- Record terminal failure with job identity and safe context; use a dead-letter or failed-job path when supported.
- Do not catch `Exception` inside the business function simply to keep the worker alive; the worker boundary should own isolation and retry policy.

## Cleanup and Transactions

- Prefer context managers for rollback, release, and close behavior.
- If cleanup itself fails, preserve the primary failure where possible and record the cleanup failure without silently replacing the root cause.
- Keep transaction boundaries explicit. Translate integrity errors only when the application can provide a meaningful conflict.
