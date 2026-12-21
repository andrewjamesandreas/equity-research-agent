# Test design and fixture performance

Tests own their synthetic inputs, fixtures and execution tooling. Keep new
coverage fast by choosing the smallest useful test scope and paying setup costs
only where the behavior needs them. The [root README](../README.md#tests-and-checks)
lists the test commands; [Run the suite](#run-the-suite) covers workers, saved
reports and CI.

## Choose the test scope

| Behavior being proved | Preferred scope |
| --- | --- |
| Pure calculations, validation or state decisions | Unit test with explicit inputs; no database fixture |
| Provider payload mapping or parsing | Small synthetic input and a stubbed external transport |
| SQL mappings, constraints or queries | Real PostgreSQL with the default `get_session` |
| Visibility after commit, recovery or concurrent service sessions | Private-schema `get_session` in `committed` mode, with independent engine-backed sessions |
| End-to-end orchestration or API wiring | A small set of representative flows; detailed input variations belong at their cheaper owning boundary |

Parametrize cases that exercise distinct behavior. Before multiplying an
expensive lifecycle test across several inputs, identify which combinations
actually need the whole lifecycle. Keep regression cases that catch different
failures, and remove duplicate assertions only when their behavior remains
covered at the appropriate boundary.

## Keep the suite lean

Every change owns the tests it leaves behind, not only the tests it adds. The
suite should grow only by the outcomes that are new.

1. Extend before you add. When an existing test or parametrization at the
   same boundary can carry the new assertion, change it.
2. Replace what the change supersedes. When behavior changes, moves or is
   removed, rewrite or delete the tests that covered the old behavior in the
   same change.
3. Reproduce a bug by sharpening the test that should have caught it. Add a
   new regression test only when no existing test covers that behavior.
4. Justify new expensive tests. A new `committed` or end-to-end lifecycle test
   needs a stated reason why a cheaper boundary cannot detect the failure, and
   its measured cost from [Measure and review the cost](#measure-and-review-the-cost).
5. Delete one-off verification. A test written only to prove one change, such
   as a before-and-after snapshot showing a refactor keeps responses
   identical, runs for that change and is removed before merge. Keep the proof
   in the commit history or pull request, not in the suite.

Speed comes from the expensive tests: database lifecycles and `committed`
sessions dominate the run, while most unit tests take milliseconds. Profile
cumulative cost before deleting tests to save time.

## Reuse expensive inputs, isolate mutable state

- Parse immutable YAML, policy snapshots and synthetic source documents once
  per module or session when every consumer can safely share the result.
  Give mutation cases their own copies or files. See the module-scoped
  `submission_configuration_yaml` fixture in
  [submission tests](services/test_research_job_submission.py).
- Use the existing session-scoped infrastructure and schema helpers in
  [conftest.py](conftest.py) and [schema_setup.py](schema_setup.py).
  `get_engine` builds the public schema once per test process with
  `alembic upgrade head`, as deployments do. `committed_schema_ddl` captures
  that migrated schema once with `pg_dump`, and `committed_schema` replays it
  into one private schema per test process. Ordinary test fixtures should reuse
  this setup instead of migrating or recreating the schema themselves.
- Keep request recordings, fake service state, events and mutable entities
  local to each test. An expensive fixture is not safe to share merely because
  broader scope makes it faster.
- Patch external services such as HTTP, model providers and Redis at their
  boundary. Keep the parser, validator, SQL and transaction behavior relevant
  to the assertion real. Reuse small tracked test inputs rather than loading
  live evaluation examples or calling providers.

## Choose database isolation deliberately

The default `get_session` runs inside an outer transaction that rolls back
after the test. Use it for ordinary repository tests. Database-backed fixture
closures are marked `integration` by [conftest.py](conftest.py), so requesting
an unnecessary database fixture also moves a test into the integration suite.

Use `@pytest.mark.parametrize("get_session", ["committed"], indirect=True)`
when the assertion requires real commits visible through independent
connections. Committed tests in one process share a private schema. After each
test, the fixture deletes every row and restarts serial sequences. When a test
changes the schema itself, such as leaving a trigger disabled, the fixture
rebuilds it from the migrated schema's DDL.
Construct service session factories with
`async_sessionmaker(get_session.bind.engine, expire_on_commit=False)`.
The `isolated_pipeline_sessions` fixture in
[pipeline tests](services/test_financial_memo_pipeline.py) is an example.

Binding a factory to `get_session.bind` shares the held connection; it cannot
prove independent transaction or concurrency behavior. Committing through the
shared `get_engine` can leave rows in the public schema that affect later
tests. Keep committed setup and readers on the private-schema engine, with
cleanup owned by the fixture. Reserve broader database construction for tests
whose contract actually requires it, such as migration coverage.

## Keep tests independent across workers

The runner keeps a module together and collects the suite before selecting a
worker's modules to preserve import-time model registration. Each process owns
its session fixtures and PostgreSQL container. Module grouping does not
authorize shared mutable state between tests.

New tests should also run directly by module. Make required model registration
explicit in the owning test setup instead of relying on another test module's
imports. Use `tmp_path`, unique resource identities and ephemeral ports. Restore
patches and caches after each test, and clean up files, tasks and subprocesses
on failure or cancellation. Coordinate concurrency tests with events or barriers
while retaining independent database sessions.

Synthetic projects that launch pytest need their own `pytest.ini`. Otherwise an
in-repository temporary directory can inherit parent settings and change collected
node IDs. The [runner tests](test_optimized_test_runner.py) place another
configuration above each project to exercise that boundary even with external
temporary files.

## Measure and review the cost

Profile the affected module with pytest's `--durations=20`. Inspect setup,
call and teardown separately; expensive setup can dominate a short test body.
JUnit reports and worker summaries provide evidence for complete runs.

Compare the same selected test inventory on the same source and machine,
without competing test or database workloads. Include collection, process and
container startup in elapsed-time comparisons. Report run counts and avoid
treating one local timing as a CI guarantee.

For new expensive fixtures or wider parametrization, include their measured
cost and why that test level is needed in the review. After changing shared
fixtures, verify their affected consumers together and check that complete
coverage still runs exactly once. Preserve assertions about commits, recovery,
isolation and cancellation when improving speed.

## Run the suite

### Configure workers and prerequisites

Each command accepts a worker count. For example, `just test 2` uses two
workers and `just test-unit 1` uses one. Supported counts are 1, 2 and 4.
Use `TEST_WORKERS` to set the default.

Docker must be running for integration tests. Each worker has its own
PostgreSQL container. Tests in the same module run together. To run a specific
test with direct pytest output, use `uv run pytest -q <test-path>`.

### Inspect saved reports

The test runner saves logs, JUnit XML, the list of collected tests and checks
that all selected tests ran. It prints the report directory. Use
`TEST_OUTPUT_DIR` to choose a new directory. Existing directories are rejected
to protect saved reports.

### Understand CI execution

The `lint-and-test (3.12)` check runs `just quality` and then `just test 2`
on one Linux runner. CI installs the CPU build of PyTorch with
`uv sync --locked --all-groups --extra ci-cpu`. The two workers share that
installation and each starts its own disposable PostgreSQL instance. The test
runner verifies that every collected test passed exactly once. CI retains the
inventory, worker logs, JUnit XML and timing summary for seven days, including
on test failure.

Keep work in progress in a draft pull request. If GitHub does not offer drafts,
start the PR title with `Draft:` to defer CI. A title prefix still allows a merge
on an unprotected branch. Draft pushes use zero hosted test minutes. CI is
the full check, so pushing runs no tests locally. Run `just test-unit` on your
Mac when you want quicker feedback before you push. Commits run formatting,
lint, type, whitespace and secret checks. The hooks are tracked in
[.githooks](../.githooks/README.md); run `just hooks-install` once to activate
them.

Mark the PR ready for review to run the full check. Opening an ordinary ready
PR, reopening it, or pushing changes to it also runs the check. Returning a PR
to draft cancels its pending or running check. While a PR is deferred, its
check shows as `lint-and-test (3.12)` skipped.

Editing a PR's title, description or base branch does not run the check. Each
commit then keeps one visible result, because GitHub shows only a commit's
newest run. After you remove the `Draft:` prefix or retarget a PR, close and
reopen it, or push a commit, to run the check.

If the target branch advances before merge, update the PR branch with
`gh pr update-branch <number>` and wait for the fresh check. This also applies
to stacked PRs. A commit on the target alone does not trigger a PR check.
A release tag such as `v1.2.3` runs the full check before the
[production release](../deploy/README.md#release-from-github-actions) deploys it.
Other tags, merges and direct pushes to `main` skip it.
