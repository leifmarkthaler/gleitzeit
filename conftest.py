"""
Root conftest.py for pytest configuration.

Tests that need running services are marked and skipped (with the reason shown)
when the service is not available, so a plain `pytest` is meaningful both with
and without a running Gleitzeit:

    @pytest.mark.redis   needs Redis       (REDIS_URL, default redis://localhost:6379)
    @pytest.mark.api     needs the API     (GLEITZEIT_API_URL, default http://localhost:8000)
                         -> start it with `gleitzeit serve`
    @pytest.mark.ui      needs the web UI  (GLEITZEIT_UI_URL, default http://localhost:8004)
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

# Every run the tests submit is labelled "test" (the client adds GLEITZEIT_LABELS):
# the run list hides them by default - test runs are not mixed with yours
os.environ.setdefault("GLEITZEIT_LABELS", "test")

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
API_URL = os.environ.get("GLEITZEIT_API_URL", "http://localhost:8000")
UI_URL = os.environ.get("GLEITZEIT_UI_URL", "http://localhost:8004")


def pytest_addoption(parser):
    parser.addoption("--run-slow", action="store_true", help="also run tests marked slow")


def pytest_configure(config):
    config.addinivalue_line("markers", "redis: needs a Redis server (REDIS_URL)")
    config.addinivalue_line("markers", "api: needs a running Gleitzeit API (gleitzeit serve)")
    config.addinivalue_line("markers", "ui: needs the Gleitzeit web UI (gleitzeit serve)")
    config.addinivalue_line("markers", "slow: long-running test, run with --run-slow")


@lru_cache(maxsize=None)
def _redis_available() -> bool:
    try:
        import redis
        redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1).ping()
        return True
    except Exception:
        return False


def _answers(url: str) -> bool:
    import urllib.request
    try:
        urllib.request.urlopen(url, timeout=2)
        return True
    except Exception as e:  # an HTTP error status still means it answers
        return hasattr(e, "code")


@lru_cache(maxsize=None)
def _api_available() -> bool:
    return _answers(f"{API_URL}/health")


@lru_cache(maxsize=None)
def _ui_available() -> bool:
    return _answers(f"{UI_URL}/login")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "slow" in item.keywords and not config.getoption("--run-slow"):
            item.add_marker(pytest.mark.skip(reason="slow test: use --run-slow"))
        if "ui" in item.keywords and not _ui_available():
            item.add_marker(pytest.mark.skip(reason=f"needs the Gleitzeit UI at {UI_URL} (gleitzeit serve)"))
        if "api" in item.keywords and not _api_available():
            item.add_marker(pytest.mark.skip(reason=f"needs the Gleitzeit API at {API_URL} (gleitzeit serve)"))
        if ({"redis", "api", "ui"} & set(item.keywords)) and not _redis_available():
            item.add_marker(pytest.mark.skip(reason=f"needs Redis at {REDIS_URL}"))
