# syntax=docker/dockerfile:1
# Small pinned CPython matching .python-version. uv installs from the lockfile.
# Secrets are never copied in: they arrive at runtime through the environment,
# an env file, or Docker secrets.

FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /uvx /bin/

ENV UV_PYTHON_DOWNLOADS=0 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_DEV=1 \
    UV_NO_CACHE=1

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable


FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

RUN groupadd --gid 10001 subaru \
    && useradd --uid 10001 --gid subaru --home-dir /home/subaru --create-home \
        --shell /usr/sbin/nologin subaru \
    && mkdir -p /state/subaru-mcp /config/subaru-mcp \
    && chown -R subaru:subaru /state /config /home/subaru

COPY --from=builder /app/.venv /app/.venv
COPY deploy/container-entrypoint.sh /usr/local/bin/subaru-mcp-entrypoint
COPY deploy/healthcheck.py /usr/local/bin/subaru-mcp-healthcheck
RUN chmod 755 /usr/local/bin/subaru-mcp-entrypoint /usr/local/bin/subaru-mcp-healthcheck

ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/tmp \
    XDG_CONFIG_HOME=/config \
    XDG_STATE_HOME=/state \
    SUBARU_MCP_TRANSPORT=http \
    SUBARU_MCP_BIND=0.0.0.0 \
    SUBARU_MCP_PORT=8765 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER subaru
WORKDIR /tmp
EXPOSE 8765
# POST /mcp without a token: 401 means the process is up. Does not call the car.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "/usr/local/bin/subaru-mcp-healthcheck"]
ENTRYPOINT ["subaru-mcp-entrypoint"]
