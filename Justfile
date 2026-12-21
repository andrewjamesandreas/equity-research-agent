set positional-arguments

test_workers := env("TEST_WORKERS", "4")

[private]
default:
    @just --list

# Check that Python source and tests are formatted without modifying files.
[group('quality')]
format-check:
    uv run ruff format --check src tests

# Apply the project's Python formatter to source and tests.
[group('quality')]
format:
    uv run ruff format src tests

# Lint Python source and tests.
[group('quality')]
lint:
    uv run ruff check src tests

# Type-check Python source.
[group('quality')]
typecheck:
    uv run ty check src

# Check package dependency direction against the import-linter contracts.
[group('quality')]
imports-check:
    PYTHONPATH=src uv run lint-imports

# Check local Markdown destinations, anchors, and documented Just recipes.
[group('quality')]
docs-check:
    uv run python scripts/check_docs.py

# Fast, non-mutating checks used by the Codex Stop hook.
[group('quality')]
quality: format-check lint typecheck imports-check docs-check

# Run unit tests in isolated processes; use `just test-unit 1` for one worker.
[group('test')]
test-unit workers=test_workers:
    uv run python tests/run_optimized_test_groups.py --suite full --workers "$1" -m "not integration"

# Requires Docker for each worker's Testcontainers PostgreSQL service.
[group('test')]
test-integration workers=test_workers:
    uv run python tests/run_optimized_test_groups.py --suite full --workers "$1" -m integration

# Run the complete suite; worker count defaults to TEST_WORKERS or four.
[group('test')]
test workers=test_workers:
    uv run python tests/run_optimized_test_groups.py --suite full --workers "$1"

# Point Git at the tracked hooks in .githooks for this clone and its worktrees.
[group('local')]
hooks-install:
    git config core.hooksPath .githooks

# Start local infrastructure (Postgres, Redis, RustFS, Prometheus, and LiteLLM).
[group('local')]
infra-up:
    docker compose up -d

# Stop local infrastructure without removing its persistent volumes.
[group('local')]
infra-down:
    docker compose down

# Start local infrastructure, then run the API, worker, and Vite in one terminal.
[group('local')]
dev-up: infra-up
    python3 scripts/run_dev.py

# Start the FastAPI application locally with live reload.
[group('local')]
api-local:
    PYTHONPATH=src uv run uvicorn main:app --host 127.0.0.1 --port 8000 --reload

# Install the locked frontend dependencies (requires Node 22.12 or newer).
[group('frontend')]
frontend-install:
    npm --prefix frontend ci

# Start the HTTPS frontend; set the API's BROWSER_ORIGIN to its printed origin.
[group('frontend')]
frontend-dev:
    npm --prefix frontend run dev

# Check frontend types and build static files into frontend/dist.
[group('frontend')]
frontend-build:
    npm --prefix frontend run build

# Check frontend TypeScript without producing a production build.
[group('frontend')]
frontend-typecheck:
    npm --prefix frontend run typecheck

# Install Chromium for the frontend browser checks.
[group('frontend')]
frontend-browser-install:
    npm --prefix frontend run test:browser:install

# Run isolated HTTPS browser checks with real auth and owned-history routes.
[group('frontend')]
frontend-test:
    npm --prefix frontend run test:browser

# Start the Taskiq worker that processes queued research jobs.
[group('local')]
worker:
    PYTHONPATH=src uv run taskiq worker app.task_queue.worker:broker --workers 2 --max-async-tasks 1

# Build the provider-independent production images with explicit configuration.
[group('production')]
production-build config:
    COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file "$1" -f compose.production.yml build

# Start the production bundle and wait for its configured health checks.
[group('production')]
production-up config:
    COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file "$1" -f compose.production.yml up -d --wait --wait-timeout 360

# Build the production images and start the stack.
[group('production')]
production-deploy config: (production-build config) (production-up config)

# Check real queue execution without a ResearchJob or provider request.
[group('production')]
production-check config:
    COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file "$1" -f compose.production.yml exec -T api python -m deploy.runtime worker

# Stop the production bundle while retaining persistent volumes.
[group('production')]
production-down config:
    COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file "$1" -f compose.production.yml down

# Build and exercise an isolated local HTTPS deployment without paid calls.
[group('production')]
production-smoke catalog:
    uv run python deploy/smoke.py "$1"

# Run the SEC retrieval evaluation with optional manifest paths and score cutoffs.
[group('evaluation')]
sec-retrieval-eval *args:
    PYTHONPATH=src uv run python -m evaluation.sec_retrieval.run "$@"

# Compare aggregate scores from two completed SEC retrieval evaluations.
[group('evaluation')]
sec-retrieval-compare first_run_id second_run_id:
    PYTHONPATH=src uv run python -m evaluation.sec_retrieval.compare "$1" "$2"

# Assess and review SEC question extraction with --live; save one quality report.
[group('evaluation')]
sec-extraction-eval *args:
    PYTHONPATH=src uv run python -m evaluation.sec_extraction.run "$@"

# Inspect, check, export, compare or replay saved extraction runs; only rerun --live calls models.
[group('evaluation')]
sec-extraction-saved *args:
    PYTHONPATH=src uv run python -m evaluation.sec_extraction.cli "$@"

# Preflight an owned memo input or explicitly dispatch one detached draft with --live.
[group('evaluation')]
memo-writer-eval *args:
    PYTHONPATH=src uv run python -m evaluation.research_memo.run run "$@"

# Attach a review, gateway spend log or recovered report to a memo evaluation attempt.
[group('evaluation')]
memo-writer-record action *args:
    PYTHONPATH=src uv run python -m evaluation.research_memo.run "$@"

# Score pinned filing outlines, body passages and chunk offsets against source labels.
[group('evaluation')]
sec-parser-eval *args:
    PYTHONPATH=src uv run python -m evaluation.sec_parser.run "$@"

# Record a parser change, replay local training and test filings, and compare the scores.
[group('evaluation')]
sec-parser-checkpoint change *args:
    PYTHONPATH=src uv run python -m evaluation.sec_parser.checkpoint "$@"

# Compare the pushed parser to its intended merge target using local Postgres and filing caches.
[group('evaluation')]
sec-parser-compare *args:
    PYTHONPATH=src uv run python -m evaluation.sec_parser.comparison "$@"

# Time parsing and chunking of the locally saved Google 2025 10-K; write JSON under .scratch.
[group('evaluation')]
chunk-time-benchmark *args:
    PYTHONPATH=src uv run python -m evaluation.chunk_time_benchmarking.benchmark_google_10k_chunking "$@"
