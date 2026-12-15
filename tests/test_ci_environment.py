"""
GPT-48 (M9-18): every CI job that runs the tests sets an isolated REDIS_URL
explicitly - tests such as test_pending_in_flight.py read it with no default,
so a job without it fails at collection, and a default would point at a
developer's Redis.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _jobs():
    return yaml.safe_load(CI.read_text())["jobs"]


def _runs_pytest(step):
    return "pytest" in str(step.get("run", ""))


def test_every_job_that_runs_pytest_sets_redis_url_to_its_own_service():
    jobs = _jobs()
    checked = 0
    for name, job in jobs.items():
        for step in job.get("steps", []):
            if not _runs_pytest(step):
                continue
            checked += 1
            env = {**job.get("env", {}), **step.get("env", {})}
            url = env.get("REDIS_URL")
            assert url, f"job {name}, step {step.get('name')}: no REDIS_URL"
            # the job's own Redis service on the runner, nothing else
            assert "redis" in job.get("services", {}), f"job {name}: no Redis service"
            assert re.fullmatch(r"redis://(localhost|127\.0\.0\.1):6379(/\d+)?", url), url
    assert checked >= 2          # the test step and the crash tests


def test_the_new_redis_tests_still_have_no_default():
    source = (ROOT / "tests" / "test_pending_in_flight.py").read_text()
    assert 'REDIS_URL = os.environ["REDIS_URL"]' in source
    assert "os.environ.get(\"REDIS_URL\"" not in source


def test_every_job_that_runs_pytest_declares_its_redis_a_test_redis():
    """GPT-129 (M91-17): the regression modules refuse a Redis not declared as a test Redis."""
    checked = 0
    for name, job in _jobs().items():
        for step in job.get("steps", []):
            if _runs_pytest(step):
                checked += 1
                env = {**job.get("env", {}), **step.get("env", {})}
                assert env.get("GLEITZEIT_REQUIRE_TEST_REDIS") == "1", f"job {name}, step {step.get('name')}"
    assert checked >= 2
