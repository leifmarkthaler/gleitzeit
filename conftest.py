"""
Root conftest.py for pytest configuration.

Tests that need running services are marked and skipped (with the reason shown)
when the service is not available, so a plain `pytest` is meaningful both with
and without a running Gleitzeit:

    @pytest.mark.redis   needs Redis       (REDIS_URL, default redis://localhost:6379)
    @pytest.mark.api     needs the API     (GLEITZEIT_API_URL, default http://localhost:8000)
                         -> start it with `gleitzeit serve`
    @pytest.mark.slow    long-running (stress) tests, only with --run-slow

    pytest -m "not api and not redis"   # pure unit tests only
"""
import os
import sys
from functools import lru_cache
from pathlib import Path

import pytest

# Add src directory to Python path
src_path = Path(__file__).parent / "src"
if str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
API_URL = os.environ.get("GLEITZEIT_API_URL", "http://localhost:8000")


def pytest_addoption(parser):
    parser.addoption("--run-slow", action="store_true", help="also run tests marked slow")


def pytest_configure(config):
    config.addinivalue_line("markers", "redis: needs a Redis server (REDIS_URL)")
    config.addinivalue_line("markers", "api: needs a running Gleitzeit API (gleitzeit serve)")
    config.addinivalue_line("markers", "slow: long-running test, run with --run-slow")


@lru_cache(maxsize=None)
def _redis_available() -> bool:
    try:
        import redis
        redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1).ping()
        return True
    except Exception:
        return False


@lru_cache(maxsize=None)
def _api_available() -> bool:
    import urllib.request
    try:
        urllib.request.urlopen(f"{API_URL}/health", timeout=2)
        return True
    except Exception as e:  # an HTTP error status still means the API answers
        return hasattr(e, "code")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "slow" in item.keywords and not config.getoption("--run-slow"):
            item.add_marker(pytest.mark.skip(reason="slow test: use --run-slow"))
        if "api" in item.keywords and not _api_available():
            item.add_marker(pytest.mark.skip(reason=f"needs the Gleitzeit API at {API_URL} (gleitzeit serve)"))
        if ("redis" in item.keywords or "api" in item.keywords) and not _redis_available():
            item.add_marker(pytest.mark.skip(reason=f"needs Redis at {REDIS_URL}"))
