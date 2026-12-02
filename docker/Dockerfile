# Gleitzeit - one image that runs `gleitzeit serve` (API, UI and all workers).
#
# Build context is the repository root:
#   docker compose -f docker/docker-compose.yml up --build
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy

# uv installs exactly the versions pinned in uv.lock (same as a local `uv sync`)
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

# Install Gleitzeit as a regular (non-editable) package into /opt/gleitzeit/.venv
WORKDIR /opt/gleitzeit
COPY pyproject.toml uv.lock README.md MANIFEST.in ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable --compile-bytecode --extra s3 \
    && rm -rf src
ENV PATH="/opt/gleitzeit/.venv/bin:${PATH}"

# Run as an unprivileged user. /app is the working directory: serve reads
# ./gleitzeit.yaml (mounted by compose; falls back to the packaged default)
# and writes worker logs to ./logs.
# ~/.gleitzeit holds the API token file (a volume in compose, so it survives rebuilds)
RUN useradd --create-home --uid 1000 gleitzeit \
    && mkdir -p /app/logs /home/gleitzeit/.gleitzeit \
    && chown -R gleitzeit:gleitzeit /app /home/gleitzeit/.gleitzeit \
    && chmod 700 /home/gleitzeit/.gleitzeit
USER gleitzeit
WORKDIR /app

EXPOSE 8000 8004

# serve stops all workers cleanly on SIGTERM (what `docker stop` sends)
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status < 500 else 1)"

CMD ["gleitzeit", "serve", "--api-host", "0.0.0.0", "--ui-host", "0.0.0.0"]
