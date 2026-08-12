# Image for the capture-side commands: ogn-migrate, ogn-livefeedlisten,
# ogn-ddb-sync, ogn-stats, ogn-measure-storage. One image, different entrypoints
# per compose service, so they cannot drift apart.

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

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

# Nothing here needs root, and the ingester holds a long-lived socket to the
# public internet.
RUN useradd --create-home --uid 10001 ogn && chown -R ogn:ogn /app
USER ogn

CMD ["ogn-livefeedlisten"]
