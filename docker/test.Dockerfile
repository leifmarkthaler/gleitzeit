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
COPY . /opt/gleitzeit
RUN useradd --create-home --uid 1000 gleitzeit && chown -R gleitzeit:gleitzeit /opt/gleitzeit
USER gleitzeit
WORKDIR /opt/gleitzeit
