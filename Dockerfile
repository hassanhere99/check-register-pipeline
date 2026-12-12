# syntax=docker/dockerfile:1
# Targets:  runtime (default) = `crp` with no dev tools;  test = adds dev deps, tests, ruff.
# Build:    docker compose build          Test:  docker compose run --rm test
FROM python:3.13-slim-bookworm AS base

# poppler-utils: pdftotext, pdftoppm.  tesseract-ocr (+ English data): `extract --method ocr`.
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

# uv from the official image, pinned (the same version as the one the lock file was made with).
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /uvx /bin/

# The virtualenv lives outside /app so bind mounts can never hide it.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

RUN useradd --create-home --uid 1000 crp && mkdir -p /app/work && chown -R crp /app /opt
WORKDIR /app
USER crp

# Dependencies first (cached until pyproject.toml or uv.lock change), then the project itself.
COPY --chown=crp pyproject.toml uv.lock README.md ./


# ---- test: dev dependencies, tests, ruff. No network needed to run. ----
FROM base AS test
RUN --mount=type=cache,target=/tmp/.cache/uv,uid=1000 \
    uv sync --frozen --all-extras --no-install-project
COPY --chown=crp src ./src
COPY --chown=crp tests ./tests
# Committed files the tests read from the repository (same relative paths; see .dockerignore).
COPY --chown=crp data/gold ./data/gold
COPY --chown=crp sql ./sql
COPY --chown=crp sources.csv agencies.csv payee_kinds.csv ./
RUN --mount=type=cache,target=/tmp/.cache/uv,uid=1000 uv sync --frozen --all-extras
CMD ["sh", "-c", "ruff check . && pytest -q"]


# ---- runtime: no dev group. The CLI runs from /app/work, where compose mounts the host files. ----
FROM base AS runtime
RUN --mount=type=cache,target=/tmp/.cache/uv,uid=1000 \
    uv sync --frozen --all-extras --no-dev --no-install-project
COPY --chown=crp src ./src
RUN --mount=type=cache,target=/tmp/.cache/uv,uid=1000 uv sync --frozen --all-extras --no-dev
WORKDIR /app/work
ENTRYPOINT ["crp"]
CMD ["--help"]
