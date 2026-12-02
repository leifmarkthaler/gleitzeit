"""
Retry policy (0.0.8, "fail fast" for code errors):

- errors from task code / configuration / final outcomes are never retried
- transient errors (connection, timeout, HTTP 5xx) are retried
- a task's own `retry:` settings decide how often; a runtime override wins
"""

import uuid

import pytest
import redis.asyncio as aioredis

from gleitzeit.core.stateless_retry_service import RetryContext, RetryDecision, StatelessRetryService


def _redis_available() -> bool:
    try:
        import redis
        redis.Redis(socket_connect_timeout=1).ping()
        return True
    except Exception:
        return False


pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not _redis_available(), reason="needs Redis on localhost:6379")]


@pytest.fixture
async def service():
    client = aioredis.from_url("redis://localhost:6379")
    yield StatelessRetryService(client, {})
    await client.aclose()


def ctx(error_type="Exception", error_msg="boom", attempt=0, wf=None):
    return RetryContext(task_id="t1", workflow_id=wf or f"wf-test-{uuid.uuid4().hex[:8]}",
                        error_type=error_type, error_msg=error_msg, current_attempt=attempt)


@pytest.mark.parametrize("error_type,error_msg", [
    ("HandlerExecutionError", "[TASK_EXECUTION_FAILED] Python execution failed: ValueError: x"),
    ("ConfigurationError", "No handler for protocol foo/v1"),
    ("SignalTimeoutError", "Signal wait timed out"),
    ("ChildWorkflowFailed", "Child workflow failed"),
    ("ValidationError", "Validation dependency v failed"),
])
async def test_not_retried(service, error_type, error_msg):
    decision, meta = await service.should_retry(ctx(error_type, error_msg), {"max_retries": 5})
    assert decision == RetryDecision.SKIP
    assert meta["reason"] == "non_retryable_error"


@pytest.mark.parametrize("error_msg", [
    "HTTP client error: Cannot connect to host 127.0.0.1:9",
    "HTTP request timed out after 30s",
    "HTTP 503 from http://example/api: unavailable",
])
async def test_transient_errors_are_retried(service, error_msg):
    decision, meta = await service.should_retry(ctx("Exception", error_msg), {"max_retries": 3, "base_delay": 0.1})
    assert decision == RetryDecision.RETRY
    assert meta["config"]["max_retries"] == 3


async def test_task_retry_settings_limit_attempts(service):
    task_retry = {"max_retries": 2, "base_delay": 0.1}
    assert (await service.should_retry(ctx(attempt=1), task_retry))[0] == RetryDecision.RETRY
    decision, meta = await service.should_retry(ctx(attempt=2), task_retry)
    assert decision == RetryDecision.MAX_ATTEMPTS
    assert meta["max_retries"] == 2


async def test_runtime_task_override_wins_over_definition(service):
    wf = f"wf-test-{uuid.uuid4().hex[:8]}"
    await service.set_retry_config({"max_retries": 0}, workflow_id=wf, task_id="t1")
    try:
        decision, _ = await service.should_retry(ctx(wf=wf), {"max_retries": 5})
        assert decision == RetryDecision.MAX_ATTEMPTS
    finally:
        await service.redis.delete(f"retry:config:task:{wf}:t1".encode())


async def test_defaults_without_task_settings(service):
    config = await service._get_retry_config(f"wf-test-{uuid.uuid4().hex[:8]}", "t1", None)
    assert config["max_retries"] >= 0 and "strategy" in config
