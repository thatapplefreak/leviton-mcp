# syntax=docker/dockerfile:1.7

# Pinned to the official Python 3.14 slim image (3.14.11, 2026-12-23).
ARG PYTHON_IMAGE=python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_NO_DEV=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM ${PYTHON_IMAGE} AS runtime
RUN useradd --uid 10001 --create-home --home-dir /home/leviton --shell /usr/sbin/nologin leviton \
    && mkdir -p /config/leviton-mcp /var/lib/leviton-mcp /app \
    && chown -R leviton:leviton /config /var/lib /home/leviton /app \
    && chmod 700 /config/leviton-mcp /var/lib/leviton-mcp
COPY --from=builder --chown=leviton:leviton /app/.venv /app/.venv
COPY --chown=leviton:leviton deploy/http-healthcheck.py deploy/recorder-healthcheck.py /app/
ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/home/leviton \
    XDG_CONFIG_HOME=/config \
    XDG_STATE_HOME=/var/lib \
    LEVITON_MCP_TRANSPORT=http \
    LEVITON_MCP_HTTP_HOST=0.0.0.0 \
    LEVITON_MCP_PORT=8766 \
    PYTHONUNBUFFERED=1
USER leviton
WORKDIR /home/leviton
EXPOSE 8766
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "/app/http-healthcheck.py"]
CMD ["leviton-mcp", "--transport", "http"]
