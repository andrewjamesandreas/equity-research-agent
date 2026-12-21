# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.9.4 AS uv
FROM python:3.12-slim-bookworm AS runtime
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src:/app PATH=/app/.venv/bin:$PATH HF_HOME=/var/cache/research/models
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --extra ci-cpu --no-install-project
COPY README.md ./
COPY src/ src/
COPY alembic/ alembic/
COPY alembic.ini ./
COPY deploy/runtime.py deploy/runtime.py
RUN useradd --uid 10001 --create-home research \
    && mkdir -p /var/cache/research/models \
    && chown -R research:research /var/cache/research
USER research
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
