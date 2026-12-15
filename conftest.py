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

# CI's declared environment (.github/workflows/ci.yml: the installed wheel, GLEITZEIT_TEST_INSTALLED=1,
# with the job's own Redis service set explicitly in REDIS_URL) is an isolated test Redis: say so
# for the regression modules that refuse any other (GLEITZEIT_REQUIRE_TEST_REDIS, GPT-129). Without
# both declarations nothing changes - a developer's Redis is never assumed to be a test Redis.
if os.environ.get("GLEITZEIT_TEST_INSTALLED") == "1" and os.environ.get("REDIS_URL"):
    os.environ.setdefault("GLEITZEIT_REQUIRE_TEST_REDIS", "1")

# The Redis database tests may empty: one per test process, so parallel runs
# (pytest -n 4, pytest-xdist) do not wipe each other's data - gw0 -> 15, gw1 -> 14,
# ...; a running `serve` uses database 0.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
TEST_DB = 15 - int(_WORKER[2:] or 0) if _WORKER.startswith("gw") else 15
assert TEST_DB >= 1, "at most 15 parallel test processes (database 0 is the server's)"
API_URL = os.environ.get("GLEITZEIT_API_URL", "http://localhost:8000")
UI_URL = os.environ.get("GLEITZEIT_UI_URL", "http://localhost:8004")


def pytest_addoption(parser):
    parser.addoption("--run-slow", action="store_true", help="also run tests marked slow")
    parser.addoption("--keep-test-runs", action="store_true",
                     help="keep the runs this session submitted (they are deleted from Redis at the end)")


_SESSION_START = None


def pytest_sessionstart(session):
    global _SESSION_START
    from datetime import datetime
    _SESSION_START = datetime.utcnow()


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
    _mark_known_defects(items)


# The second auditor's regression tests (tests/test_auditor2_*.py, tests/test_a2_*.py; and the probe
# cases tests/test_m91_*.py with tests/v059_signals.py and tests/old-*.json, M91-18) are kept
# byte-identical to the auditors' copies (hashes: claude-auditor-1
# evidence/gleitzeit-0.5.9-gpt-reproduction/overlay-hashes.txt; the 0.5.9.1 candidate report). Their cases for defects this
# release does not fix are marked here as strict expected failures, by node ID, with the finding:
# a case that starts passing fails the run, so the list has to be updated with the fix.
KNOWN_DEFECTS = {
    # fixed in this release, one commit per finding (the entries are removed by the fix)
    # the second auditor's probe cases on 416653666 (M91-18), fixed in this revision
    # the second auditor's boundary cases on 3b0d1c715 (test_revision_boundaries.py) and GPT-133
    "tests/test_revision_boundaries.py::test_adjacent_reply[True-acquire]": "GPT-130 (M91-2/M91-14)",
    "tests/test_revision_boundaries.py::test_adjacent_reply[True-release]": "GPT-130 (M91-2/M91-14)",
    "tests/test_revision_boundaries.py::test_collection_outside_ci[installed]": "GPT-134 (M91-17)",
    # known limitations of 0.5.9.1, targeted for 0.5.10 (M91-9)
    "tests/test_a2_settlement.py::test_failure_redelivery[2-True]": "GPT-103, targeted for 0.5.10",
    "tests/test_a2_settlement.py::test_failure_redelivery[3-True]": "GPT-103, targeted for 0.5.10",
    "tests/test_a2_settlement.py::test_cancel_during_handoff[between-timer]": "GPT-105, targeted for 0.5.10",
    "tests/test_a2_settlement.py::test_cancel_during_handoff[between-signal]": "GPT-105, targeted for 0.5.10",
    "tests/test_auditor2_progress.py::test_delivery_beyond_prefix[1000]": "GPT-91, targeted for 0.5.10",
    "tests/test_auditor2_progress.py::test_arrival_during_cleanup[True]": "GPT-92, targeted for 0.5.10",
    # the same files' cases for findings outside the 0.5.9.1 criteria
    "tests/test_auditor2_inputs.py::test_result_missing_path[True-True]": "GPT-93, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_nested_report_contract": "GPT-93, not in 0.5.9.1",
    "tests/test_auditor2_report_seal.py::test_seal_check_summary[nested-miss]": "GPT-93, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_remove_task_only": "GPT-96, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_file_more_on_boundary": "GPT-99, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_sdk_fields[result]": "GPT-100, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_sdk_fields[time]": "GPT-100, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_wait_deadline[True-task]": "GPT-101, not in 0.5.9.1",
    "tests/test_auditor2_inputs.py::test_wait_deadline[True-workflow]": "GPT-101, not in 0.5.9.1",
    "tests/test_a2_contracts.py::test_changed_request[vllm-base]": "GPT-106, not in 0.5.9.1",
    "tests/test_a2_contracts.py::test_changed_request[openai-explicit]": "GPT-106, not in 0.5.9.1",
    "tests/test_a2_settlement.py::test_heartbeat_with_no_current_spec": "GPT-107, not in 0.5.9.1",
    "tests/test_a2_contracts.py::test_alias_agreement": "GPT-108, not in 0.5.9.1",
    "tests/test_a2_retry_edges.py::test_permanent_replay[True]": "GPT-113, not in 0.5.9.1",
    # signal changes withdrawn (narrowed, cdeb9e1): genuine defect reproductions, by finding
    "tests/test_auditor2_deadlines.py::test_same_name_after_expiry[True]": "GPT-89, targeted for 0.5.10",
    "tests/test_auditor2_deadlines.py::test_signal_deadline[late]": "GPT-90, targeted for 0.5.10",
    "tests/test_m91_independent.py::test_upgrade_expiry[False]": "GPT-89, targeted for 0.5.10",
    "tests/test_m91_independent.py::test_upgrade_expiry[True]": "GPT-127, targeted for 0.5.10",
    "tests/test_m91_independent.py::test_recorded_deadline[shared]": "GPT-90, targeted for 0.5.10",
    "tests/test_m91_independent.py::test_recorded_deadline[ordinary]": "GPT-90, targeted for 0.5.10",
    "tests/test_m91_independent.py::test_recorded_deadline[restart]": "GPT-128, targeted for 0.5.10",
    "tests/test_signal_upgrade.py::test_an_expired_old_entry_never_beats_a_fresh_payload[True]": "GPT-127, targeted for 0.5.10",
    "tests/test_signal_upgrade.py::test_an_expired_old_entry_never_beats_a_fresh_payload[False]": "GPT-127, targeted for 0.5.10",
    "tests/test_revision_boundaries.py::test_old_payload[ordinary]": "GPT-89, targeted for 0.5.10",
    "tests/test_revision_boundaries.py::test_old_payload[both-old]": "GPT-131, targeted for 0.5.10",
    "tests/test_revision_boundaries.py::test_old_payload[at-999]": "GPT-131, targeted for 0.5.10",
    "tests/test_revision_boundaries.py::test_old_payload[at-1000]": "GPT-131, targeted for 0.5.10",
    "tests/test_revision_boundaries.py::test_timeout_interruption[True-none]": "GPT-90, targeted for 0.5.10",
    "tests/test_timeout_publication.py::test_failure_notification[before]": "GPT-133 (present in v0.5.9), targeted for 0.5.10",
    # signal changes withdrawn: cases that stop because 0.5.9.1-only metadata is absent (not a defect verdict)
    "tests/test_signal_timeout_recovery.py::test_a_timeout_cut_after_its_registration_was_removed_still_fails_the_wait": "depends on 0.5.9.1-only recovery metadata, removed with the signal changes (narrowed, cdeb9e1)",
    "tests/test_revision_boundaries.py::test_timeout_interruption[False-index]": "depends on 0.5.9.1-only recovery metadata, removed with the signal changes (narrowed, cdeb9e1)",
    "tests/test_revision_boundaries.py::test_timeout_interruption[True-index]": "depends on 0.5.9.1-only recovery metadata, removed with the signal changes (narrowed, cdeb9e1)",
    "tests/test_revision_boundaries.py::test_timeout_interruption[False-before-event]": "depends on 0.5.9.1-only recovery metadata, removed with the signal changes (narrowed, cdeb9e1)",
    "tests/test_revision_boundaries.py::test_timeout_interruption[False-after-event]": "depends on 0.5.9.1-only recovery metadata, removed with the signal changes (narrowed, cdeb9e1)",
}


def _mark_known_defects(items):
    for item in items:
        reason = KNOWN_DEFECTS.get(item.nodeid)
        if reason:
            item.add_marker(pytest.mark.xfail(strict=True, reason=f"known defect: {reason}"))
