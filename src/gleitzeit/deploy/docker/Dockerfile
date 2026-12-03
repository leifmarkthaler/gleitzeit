# Gleitzeit @GLEITZEIT_VERSION@ - one container running `gleitzeit serve`
# (API, UI and all workers). Written by `gleitzeit docker init`.
#
# Installs gleitzeit @GLEITZEIT_VERSION@ from PyPI. To install a local build
# instead, put its wheel (gleitzeit-*.whl) into ./wheels before building.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

COPY wheels/ /tmp/wheels/
RUN set -e; \
    wheel=$(ls /tmp/wheels/gleitzeit-*.whl 2>/dev/null | head -1 || true); \
    if [ -n "$wheel" ]; then pip install "${wheel}[s3]"; \
    else pip install "gleitzeit[s3]==@GLEITZEIT_VERSION@"; fi; \
    rm -rf /tmp/wheels

# Run as an unprivileged user. /app is the working directory: serve reads
# ./gleitzeit.yaml (mounted by compose) and writes worker logs to ./logs.
# ~/.gleitzeit holds the API token (a volume, so it survives rebuilds).
RUN useradd --create-home --uid 1000 gleitzeit \
    && mkdir -p /app/logs /home/gleitzeit/.gleitzeit \
    && chown -R gleitzeit:gleitzeit /app /home/gleitzeit/.gleitzeit \
    && chmod 700 /home/gleitzeit/.gleitzeit
USER gleitzeit
WORKDIR /app

EXPOSE 8000 8004
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status < 500 else 1)"

CMD ["gleitzeit", "serve", "--api-host", "0.0.0.0", "--ui-host", "0.0.0.0"]
