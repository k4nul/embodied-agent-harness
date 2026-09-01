# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.12.8 AS uv
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH=/app/.venv/bin:$PATH

RUN groupadd --system --gid 10001 eah \
    && useradd --system --uid 10001 --gid eah --home-dir /app --shell /usr/sbin/nologin eah

WORKDIR /app
COPY --from=uv /uv /uvx /bin/
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --all-extras --no-install-project \
    && uv sync --frozen --no-dev --all-extras

COPY alembic.ini Makefile ./
COPY migrations ./migrations
COPY config ./config
COPY capabilities ./capabilities
COPY devices ./devices
COPY prompts ./prompts
COPY tasks ./tasks
COPY web ./web
COPY examples ./examples
RUN mkdir -p /app/data && chown -R eah:eah /app

USER eah
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

CMD ["eah", "serve"]
