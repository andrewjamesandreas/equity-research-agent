# Testing Python

Read this reference when adding or changing tests, designing testability, or modifying behavior at an external boundary.

For this repository, read [test design and fixture performance](../../../../tests/README.md)
before adding tests, changing fixture scope, or profiling the suite. Its
[Keep the suite lean](../../../../tests/README.md#keep-the-suite-lean) rules
decide whether a change extends, replaces, or adds a test.

## Test the Contract

- Test observable behavior, public contracts, invariants, and meaningful failure modes.
- Make a test fail for a confirmed bug before the fix. Sharpen the existing test that should have caught it; add a new one only when none covers that behavior.
- Update or delete tests whose behavior the change supersedes.
- Remove tests written only to verify one change, such as refactor snapshots, before merge.
- Do not mirror the implementation line by line or assert incidental call order unless order is itself the contract.
- Prefer one clear behavioral reason for each test failure.
- Structure tests as Arrange–Act–Assert (AAA). Keep the phases clear through code order; add phase comments only when needed for clarity.
- Name test functions for the scenario and expected outcome, even when long. Reserve docstrings and inline comments for context the name and code cannot express.

## Choose the Test Level

| Question | Test type |
| --- | --- |
| Does pure logic produce the correct result? | Unit |
| Do owned components collaborate correctly? | Component/integration |
| Does our adapter still match an external protocol? | Contract |
| Does the real database mapping/query work? | Database integration |
| Does a critical user flow work through deployed boundaries? | End-to-end |

Use the lowest level that can detect the failure reliably, then add higher-level coverage for integration risk. Do not require every behavior to be repeated at every level.

## Unit Tests

- Keep pure domain tests deterministic and fast.
- Use realistic values and assert the whole meaningful result where practical.
- Parametrize true variations of one behavior. Split cases when setup or expected behavior differs materially.
- Cover boundary values, invalid inputs, empty inputs, and error paths that change caller behavior.
- Avoid testing standard-library or framework behavior that the code merely delegates unchanged.

## Fixtures

- Prefer small fixtures with explicit defaults and local overrides.
- Use factory fixtures/builders when tests need variations; avoid one giant fixture graph.
- Match fixture scope to resource cost and isolation requirements.
- Do not let shared mutable fixtures leak state between tests.
- Keep important data visible in the test rather than hidden behind several fixture layers.

## Mocking

- Mock at an external or non-deterministic boundary: HTTP client, clock, random source, email gateway, queue, filesystem adapter, or expensive service.
- Prefer fakes for stateful collaborators when they preserve useful behavior more clearly than many mock expectations.
- Patch the name used by the system under test, not the original definition.
- Use autospeccing or typed fakes when available so doubles track the interface.
- Assert returned state and effects first. Assert collaborator calls only when the interaction is part of the contract.
- Do not mock a chain of internal functions merely to isolate one method; that couples tests to implementation.

## External APIs

Separate four concerns:

1. Test request construction and response mapping with a stubbed transport.
2. Test representative success, pagination, malformed payloads, rate limits, timeouts, and documented error responses.
3. Keep sanitized response fixtures small and intentional; do not depend on a huge unreviewed production payload.
4. Maintain a small opt-in contract or smoke suite against the real sandbox/API when drift is a material risk.

Never make ordinary unit tests depend on live network access, credentials, rate limits, or mutable third-party data. Verify retry behavior with a controllable clock/backoff and assert the stop condition.

## Databases

- Unit-test query-independent decisions without a database.
- Integration-test ORM mappings, constraints, transactions, joins, dialect-specific SQL, migrations, and vector/database extensions against the real database engine when these behaviors matter.
- Roll back or recreate isolated state for each test. Parallel tests must not share identifiers accidentally.
- Assert persistence outcomes after the same transaction boundaries used in production.
- Do not replace a relational database with an in-memory substitute when the test concerns SQL semantics.

## Async Code and Workers

- Use the framework's async test support; do not nest ad hoc event loops.
- Test cancellation, timeout, cleanup, and concurrency limits where they are part of behavior.
- For background jobs, call the job's application function directly for most tests. Test queue serialization, acknowledgement, retry, and worker boot separately at integration level.
- Replace sleep-based synchronization with events, barriers, or controllable clocks.

## Test Quality Checks

- A test must fail when the intended behavior is broken.
- Randomness must be seeded or injected.
- Time and timezone must be explicit when relevant.
- Cleanup must run even after failure.
- Flaky tests are defects; fix the source rather than adding blind retries.
- Coverage is a diagnostic. Do not create low-value assertions solely to increase a percentage.
