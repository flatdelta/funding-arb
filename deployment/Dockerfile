# Stage: base - minimal runtime
FROM python:3.14-slim AS base

ENV PATH="/venv/bin:$PATH" \
    VIRTUAL_ENV="/venv" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Stage: build - install dependencies
FROM base AS build

COPY --from=ghcr.io/astral-sh/uv:0.7.8 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/venv \
    UV_LINK_MODE=copy

RUN uv venv /venv

# git: one dependency (lighter-sdk, pinned to the v1.1.0 tag for its
# ctypes-ABI-matched signer .so) resolves from a git URL, and uv shells out to
# git for it. Build-stage only - the runtime image stays slim.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Layer 1: deps only (cached until lockfile changes)
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Stage: final - production image
FROM base AS final

ARG GIT_REVISION=unknown
ENV GIT_REVISION=$GIT_REVISION

# A stamp that can be skipped silently is not a stamp. `make` exports the real
# commit, a bare `docker compose build` does not, and the image then carries
# the literal "unknown" - which reads in the logs as "no information available"
# rather than "the provenance guard is off".
RUN if [ -z "$GIT_REVISION" ] || [ "$GIT_REVISION" = "unknown" ]; then \
        echo "GIT_REVISION is not set. Build via 'make build' (exports it), or pass" >&2; \
        echo "  --build-arg GIT_REVISION=\$(git rev-parse --short=12 HEAD)" >&2; \
        exit 1; \
    fi

RUN groupadd --system --gid 1000 botuser && \
    useradd  --system --uid 1000 --gid botuser --no-create-home botuser

COPY --from=build --chown=botuser:botuser /venv /venv

WORKDIR /app

# Application code
COPY --chown=botuser:botuser bot/ ./bot/
COPY --chown=botuser:botuser backtester/ ./backtester/
COPY --chown=botuser:botuser data_daemon/ ./data_daemon/
COPY --chown=botuser:botuser api/ ./api/
COPY --chown=botuser:botuser shared/ ./shared/
COPY --chown=botuser:botuser treasury/ ./treasury/
COPY --chown=botuser:botuser guardian/ ./guardian/
COPY --chown=botuser:botuser vendor/ ./vendor/

# Alembic config (migrations are inside bot/infrastructure/persistence/;
# treasury's own chain is configured programmatically via build_alembic_config).
COPY --chown=botuser:botuser alembic.ini ./
COPY --chown=botuser:botuser config_treasury.json ./

RUN mkdir -p /app/logs /app/data_ccxt && \
    chown -R botuser:botuser /app/logs /app/data_ccxt

USER botuser

# Default: run the trading bot. Override in compose for other commands.
CMD ["python", "-m", "bot", "run"]
