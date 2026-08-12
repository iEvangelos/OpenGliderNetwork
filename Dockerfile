# Two build targets from one base:
#
#   --target capture  ogn-migrate, ogn-livefeedlisten, ogn-ddb-sync, ogn-stats
#   --target api      the read-only HTTP API
#
# Shared base so the dependency install is defined once, but the capture image
# does not ship a web framework it never runs, and the API image does not ship
# the ingester. They are separate deployments on purpose - the map application
# is expected to change far more often than capture.

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS base

# UV_COMPILE_BYTECODE trades a slower build for faster process start; the
# ingester is long-lived so this barely matters, but the one-shot migrate and
# daily sync both benefit. UV_LINK_MODE=copy silences the hardlink warning that
# comes from the cache and the target being on different layers.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    # Pin the interpreter to the one this image ships. requires-python is
    # ">=3.13.13", so uv would otherwise resolve to the newest it can find and
    # download 3.14 - despite the image tag saying 3.13.
    #
    # That matters because ogn-parser is a Rust extension. It publishes cp313
    # wheels for every platform, but cp314 wheels only for x86_64 and i686. So
    # an unpinned build fails on arm64 (no wheel, falls back to compiling Rust)
    # and *succeeds* on x86_64 - quietly running a different Python than local
    # development. Downloads are disabled so a mismatch fails loudly here rather
    # than diverging per architecture.
    UV_PYTHON=3.13 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies resolve from the lockfile alone, so this layer is cached until
# the lockfile changes - source edits do not trigger a reinstall.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# README.md is needed at build time: pyproject declares it as the project readme
# and the build backend reads it.
COPY README.md ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev

COPY db/ ./db/

ENV PATH="/app/.venv/bin:$PATH" \
    # migrate.py otherwise locates migrations relative to its own file, which
    # only resolves correctly for an editable install. Being explicit means the
    # image keeps working regardless of how the project is installed.
    OGN_MIGRATIONS_DIR=/app/db/migrations

# Nothing here needs root, and both processes hold sockets open to the network.
RUN useradd --create-home --uid 10001 ogn && chown -R ogn:ogn /app
USER ogn


FROM base AS capture
CMD ["ogn-livefeedlisten"]


FROM base AS api
USER root
RUN uv sync --frozen --no-dev --extra api && chown -R ogn:ogn /app
USER ogn
EXPOSE 8000
# One worker by default. The queries are short and the pool is shared per
# process, so scale with replicas rather than workers if it ever needs it.
CMD ["uvicorn", "ogn_api.main:app", "--host", "0.0.0.0", "--port", "8000"]


# Static map application. nginx also reverse-proxies the API beneath the same
# origin, so the page has no CORS to negotiate and no API hostname baked in.
FROM nginx:1.27-alpine AS web
COPY web/nginx.conf /etc/nginx/conf.d/default.conf
COPY web/static/ /usr/share/nginx/html/
EXPOSE 8080
