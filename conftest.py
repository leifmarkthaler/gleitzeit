"""
Root conftest.py for pytest configuration.

Tests that need running services are marked and skipped (with the reason shown)
when the service is not available, so a plain `pytest` is meaningful both with
and without a running Gleitzeit:

    @pytest.mark.redis   needs Redis       (REDIS_URL, default redis://localhost:6379)
    @pytest.mark.api     needs the API     (GLEITZEIT_API_URL - no default: a test server)
    @pytest.mark.ui      needs the web UI  (GLEITZEIT_UI_URL - no default)

Only a Redis designated for tests is used: database 0 must hold the key
`gleitzeit:test-instance` (scripts/test_stack.sh sets it on the Redis it
starts; CI sets it on its service). Tests that need Redis or a server are
skipped, with that reason, against any other Redis - a developer's own Redis
is only asked whether it carries the key, never written to. With
GLEITZEIT_REQUIRE_TEST_REDIS=1 (CI, the stack) such a run stops instead.
Port numbers alone do not tell a test server from a real one; the API is used
only when GLEITZEIT_API_URL names it.
    @pytest.mark.slow    long-running (stress) tests, only with --run-slow

    pytest -m "not api and not redis"   # pure unit tests only
"""
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

import pytest

# Add src directory to Python path - unless the installed package is under test
# (CI: the built wheel in a fresh environment, GLEITZEIT_TEST_INSTALLED=1, with
# `-o pythonpath=` for pytest.ini's `pythonpath = src`)
src_path = Path(__file__).parent / "src"
if os.environ.get("GLEITZEIT_TEST_INSTALLED") != "1" and str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))

# Every run the tests submit is labelled "test" (the client adds GLEITZEIT_LABELS):
# the run list hides them by default - test runs are not mixed with yours
os.environ.setdefault("GLEITZEIT_LABELS", "test")

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")

# The Redis database tests may empty: one per test process, so parallel runs
# (pytest -n 4, pytest-xdist) do not wipe each other's data - gw0 -> 15, gw1 -> 14,
# ...; a running `serve` uses database 0.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
TEST_DB = 15 - int(_WORKER[2:] or 0) if _WORKER.startswith("gw") else 15
assert TEST_DB >= 1, "at most 15 parallel test processes (database 0 is the server's)"
# The test database on the configured Redis (REDIS_URL) - never a fixed host:port:
# tests that named localhost:6379 used the machine's own Redis whatever REDIS_URL said
TEST_REDIS_URL = re.sub(r"/\d*$", "", REDIS_URL) + f"/{TEST_DB}"
# No defaults: a test that reaches a server must be pointed at one (the default
# localhost:8000 was the developer's own server - tests ran against it)
API_URL = os.environ.get("GLEITZEIT_API_URL") or "http://127.0.0.1:9"     # nothing listens on 9
UI_URL = os.environ.get("GLEITZEIT_UI_URL") or "http://127.0.0.1:9"
DESIGNATION_KEY = "gleitzeit:test-instance"


def pytest_addoption(parser):
    parser.addoption("--run-slow", action="store_true", help="also run tests marked slow")
    parser.addoption("--keep-test-runs", action="store_true",
                     help="keep the runs this session submitted (they are deleted from Redis at the end)")


_SESSION_START = None


def pytest_sessionstart(session):
    global _SESSION_START
    from datetime import datetime
    _SESSION_START = datetime.utcnow()


NOT_DESIGNATED = (f"the Redis at {REDIS_URL} is not designated for tests (no key {DESIGNATION_KEY!r} "
                  f"in database 0) - use scripts/test_stack.sh, or SET that key on a Redis you started for tests")


def pytest_collection_finish(session):
    """Where a run must not pass by skipping (CI, the test stack:
    GLEITZEIT_REQUIRE_TEST_REDIS=1), a Redis that is not designated stops it."""
    if os.environ.get("GLEITZEIT_REQUIRE_TEST_REDIS") == "1" and _redis_designated() is not True \
            and any({"redis", "api", "ui"} & set(item.keywords) for item in session.items):
        pytest.exit(NOT_DESIGNATED, returncode=4)


@lru_cache(maxsize=None)
def _redis_designated_cached():
    return _redis_designated()


def _redis_designated():
    """True: the Redis is a test instance; False: it answers and is not; None: unreachable."""
    try:
        import redis
        client = redis.Redis.from_url(REDIS_URL, db=0, socket_connect_timeout=1)
        return bool(client.exists(DESIGNATION_KEY))
    except Exception:
        return None


def pytest_sessionfinish(session, exitstatus):
    """Delete the runs this session submitted (label "test", finished) from Redis
    - a few hundred per run of the suite, thousands a day otherwise, which the
    lists and the archiver had to look past. Once, in the process that runs the
    session (not in every parallel worker); --keep-test-runs keeps them."""
    if os.environ.get("PYTEST_XDIST_WORKER") or session.config.getoption("--keep-test-runs"):
        return
    if _SESSION_START is None or not _api_available():
        return
    import asyncio
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location(
            "clean_test_runs", Path(__file__).parent / "scripts" / "clean_test_runs.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        deleted = asyncio.run(module.clean(API_URL, since=_SESSION_START))
        if deleted:
            session.config.get_terminal_writer().line(
                f"deleted the {deleted} test run(s) of this session from Redis (--keep-test-runs keeps them)")
    except Exception as e:                       # cleaning up never fails the suite
        session.config.get_terminal_writer().line(f"could not delete this session's test runs: {e}")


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
    return bool(os.environ.get("GLEITZEIT_API_URL")) and _answers(f"{API_URL}/health")


@lru_cache(maxsize=None)
def _ui_available() -> bool:
    return bool(os.environ.get("GLEITZEIT_UI_URL")) and _answers(f"{UI_URL}/login")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "slow" in item.keywords and not config.getoption("--run-slow"):
            item.add_marker(pytest.mark.skip(reason="slow test: use --run-slow"))
        if "ui" in item.keywords and not _ui_available():
            item.add_marker(pytest.mark.skip(reason="needs a test Gleitzeit UI (GLEITZEIT_UI_URL; scripts/test_stack.sh)"))
        if "api" in item.keywords and not _api_available():
            item.add_marker(pytest.mark.skip(reason="needs a test Gleitzeit API (GLEITZEIT_API_URL; scripts/test_stack.sh)"))
        if ({"redis", "api", "ui"} & set(item.keywords)) and not _redis_available():
            item.add_marker(pytest.mark.skip(reason=f"needs Redis at {REDIS_URL}"))
        elif ({"redis", "api", "ui"} & set(item.keywords)) and _redis_designated_cached() is False:
            item.add_marker(pytest.mark.skip(reason=NOT_DESIGNATED))     # never touched


async def open_run(redis, *workflow_ids, status: str = "running", **fields):
    """Give runs a state hash, as submission does (core/run_ids.claim): every
    run-scoped write requires one since 0.5.9 (core/run_guard.py) - a test that
    writes a run's keys without it writes nothing."""
    from gleitzeit.core.sharding import default_sharding
    for wf in workflow_ids:
        await redis.hset(default_sharding.get_workflow_key("state", wf).encode(),
                         mapping={b"workflow_id": wf.encode(), b"status": status.encode(),
                                  **{k.encode(): str(v).encode() for k, v in fields.items()}})
