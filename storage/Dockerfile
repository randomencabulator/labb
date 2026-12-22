# labb-storage: S3-compatible storage for labb's apps (see compose.yaml's apps-storage)

FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PORT=9000 \
    STORAGE_DATA=/data

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev

# A user of its own; the folders are made here so new volumes mounted on them are its
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin storage \
 && mkdir -p /data /run/labb-apps-storage && chown storage:storage /data /run/labb-apps-storage
USER storage

EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9000/_labb/health', timeout=4)"]

CMD ["/app/.venv/bin/python", "-m", "labb_storage"]
