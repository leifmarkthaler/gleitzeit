# The test image (scripts/test_stack.sh): this checkout with its test
# dependencies. `gleitzeit serve` and the tests run in one container - tasks
# write into the tests' temporary folders and call servers the tests start on
# 127.0.0.1 - with Redis in a container of its own. Nothing of the host is used.
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends curl procps >/dev/null \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/gleitzeit
COPY pyproject.toml uv.lock README.md MANIFEST.in ./
COPY src ./src
RUN uv sync --frozen --no-dev --extra test --extra s3 --extra prov
ENV PATH="/opt/gleitzeit/.venv/bin:${PATH}"
# The RO-Crate validator's remote documents (profile resources and the JSON-LD
# contexts the exported crates use), fetched here, at build time: the stack's
# network is internal, so the tests validate offline, from this cache only
# (tests/test_export_e2e.py passes --offline when GLEITZEIT_ROCRATE_CACHE is set).
# (--cache-path is a prefix: the cache is the SQLite file /opt/rocrate-cache/http.sqlite)
ENV GLEITZEIT_ROCRATE_CACHE=/opt/rocrate-cache/http
RUN mkdir -p /opt/rocrate-cache && rocrate-validator cache warm --cache-path "$GLEITZEIT_ROCRATE_CACHE" -p provenance-run-crate-0.6 \
      -u https://w3id.org/ro/crate/1.3/context -u https://w3id.org/ro/terms/workflow-run/context
COPY . /opt/gleitzeit
RUN useradd --create-home --uid 1000 gleitzeit && chown -R gleitzeit:gleitzeit /opt/gleitzeit /opt/rocrate-cache
USER gleitzeit
WORKDIR /opt/gleitzeit
