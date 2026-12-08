"""
Test stateless retry implementation.

Verifies that retry logic works correctly with all state in Redis.
"""

import pytest
import pytest_asyncio
import asyncio
import time
import json
from unittest.mock import Mock, AsyncMock, patch
import redis.asyncio as aioredis

from gleitzeit.core.stateless_retry_service import (
    StatelessRetryService,
    RetryContext,
    RetryDecision
)
from gleitzeit.workers.retry_worker import RetryWorker
from gleitzeit.core.models import TaskStatus
from conftest import TEST_DB


@pytest_asyncio.fixture
async def redis_client():
    """Create test Redis client"""
    # Use fake redis or mock for testing
    redis = AsyncMock()

    # Mock basic Redis operations
    redis.hgetall = AsyncMock(return_value={})
    redis.hset = AsyncMock()
    redis.hincrby = AsyncMock()
    redis.xadd = AsyncMock()
    redis.zadd = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock()
    redis.eval = AsyncMock(return_value=1)  # Budget check passes
    redis.expire = AsyncMock()
    redis.zcard = AsyncMock(return_value=0)

    return redis


class TestStatelessRetryService:
    """Test the stateless retry service"""

    @pytest.mark.asyncio
    async def test_retry_decision_retryable_error(self, redis_client):
        """Test retry decision for retryable errors"""
        service = StatelessRetryService(redis_client)

        context = RetryContext(
            task_id="task1",
            workflow_id="wf1",
            error_type="ConnectionError",
            error_msg="Connection refused",
            current_attempt=0
        )

        decision, metadata = await service.should_retry(context)

        assert decision == RetryDecision.RETRY
        assert 'delay' in metadata
        assert metadata['delay'] > 0

    @pytest.mark.asyncio
    async def test_retry_decision_non_retryable_error(self, redis_client):
        """Test retry decision for non-retryable errors"""
        service = StatelessRetryService(redis_client)

        context = RetryContext(
            task_id="task1",
            workflow_id="wf1",
            error_type="ValueError",
            error_msg="Invalid value",
            current_attempt=0
        )

        decision, metadata = await service.should_retry(context)

        assert decision == RetryDecision.SKIP
        assert metadata['reason'] == 'non_retryable_error'

    @pytest.mark.asyncio
    async def test_retry_decision_max_attempts(self, redis_client):
        """Test retry decision when max attempts reached"""
        service = StatelessRetryService(redis_client)

        context = RetryContext(
            task_id="task1",
            workflow_id="wf1",
            error_type="ConnectionError",
            error_msg="Connection refused",
            current_attempt=5  # Exceeds default max
        )

        decision, metadata = await service.should_retry(context)

        assert decision == RetryDecision.MAX_ATTEMPTS
        assert metadata['current_attempt'] == 5

    @pytest.mark.asyncio
    async def test_budget_exhaustion_defers_instead_of_failing(self, redis_client):
        """An exhausted retry budget delays the retry (spreading a retry storm)
        instead of failing the task for good - it still has attempts left."""
        redis_client.eval = AsyncMock(return_value=0)      # budget used up

        service = StatelessRetryService(redis_client)

        context = RetryContext(
            task_id="task1",
            workflow_id="wf1",
            error_type="ConnectionError",
            error_msg="Connection refused",
            current_attempt=0
        )

        decision, metadata = await service.should_retry(context)

        assert decision == RetryDecision.RETRY
        assert metadata['budget_deferred'] is True
        assert 60 <= metadata['delay'] <= 120

    @pytest.mark.asyncio
    async def test_deferred_retries_still_end_at_max_attempts(self, redis_client):
        redis_client.eval = AsyncMock(return_value=0)
        service = StatelessRetryService(redis_client)
        context = RetryContext(task_id="t", workflow_id="wf1", error_type="ConnectionError",
                               error_msg="Connection refused", current_attempt=5)
        decision, _ = await service.should_retry(context, {"max_retries": 2})
        assert decision == RetryDecision.MAX_ATTEMPTS

    @pytest.mark.asyncio
    async def test_delay_calculation(self, redis_client):
        """Test delay calculation strategies"""
        service = StatelessRetryService(redis_client)

        context = RetryContext(
            task_id="task1",
            workflow_id="wf1",
            error_type="Error",
            error_msg="Test",
            current_attempt=2
        )

        # Test exponential
        delay = await service.calculate_delay(
            context,
            {'strategy': 'exponential', 'base_delay': 1.0, 'multiplier': 2.0}
        )
        assert delay == 4.0  # 1 * 2^2

        # Test linear
        delay = await service.calculate_delay(
            context,
            {'strategy': 'linear', 'base_delay': 1.0, 'multiplier': 2.0}
        )
        assert delay == 6.0  # 1 * (2+1) * 2

        # Test fixed
        delay = await service.calculate_delay(
            context,
            {'strategy': 'fixed', 'base_delay': 5.0}
        )
        assert delay == 5.0

    @pytest.mark.asyncio
    async def test_metrics_recording(self, redis_client):
        """Test that metrics are recorded correctly"""
        service = StatelessRetryService(redis_client)

        await service.record_retry_success("wf1", "task1")

        # Verify Redis calls
        redis_client.hincrby.assert_called()
        calls = redis_client.hincrby.call_args_list

        # Should increment success counters
        assert any('successful_retries' in str(call) for call in calls)

    @pytest.mark.asyncio
    async def test_configuration_hierarchy(self, redis_client):
        """Test configuration retrieval hierarchy"""
        service = StatelessRetryService(redis_client)

        # Mock task-specific config
        redis_client.hgetall = AsyncMock(side_effect=[
            {b'max_retries': b'5', b'base_delay': b'2.0'},  # Task config
            {},  # Workflow config (empty)
            {}   # Global config (empty)
        ])

        config = await service._get_retry_config("wf1", "task1")

        assert config['max_retries'] == 5
        assert config['base_delay'] == 2.0

    @pytest.mark.asyncio
    async def test_set_retry_config(self, redis_client):
        """Test setting retry configuration"""
        service = StatelessRetryService(redis_client)

        config = {
            'max_retries': 3,
            'base_delay': 1.5,
            'strategy': 'exponential_jitter'
        }

        await service.set_retry_config(config, workflow_id="wf1")

        # Verify Redis hset was called
        redis_client.hset.assert_called()
        call_args = redis_client.hset.call_args

        # Check that config was encoded properly
        assert call_args[0][0] == b'retry:config:workflow:wf1'


# ---------------------------------------------------------------- RetryWorker (real Redis)


needs_redis = pytest.mark.redis


@pytest_asyncio.fixture
async def retry_env():
    """A RetryWorker on real Redis plus a unique workflow with one task."""
    import uuid
    from gleitzeit.core.sharding import default_sharding as sh
    from gleitzeit.workers.base import WorkerConfig

    client = aioredis.from_url(f"redis://localhost:6379/{TEST_DB}")     # this process's test database, not the server's
    worker = RetryWorker(WorkerConfig(worker_type="retry", worker_id="retry-test", consumer_group="retry-group"))
    worker.redis = client
    worker.retry_service = StatelessRetryService(client, {})
    worker.event_store = AsyncMock()

    wf, task = f"workflow-test-{uuid.uuid4().hex[:10]}", "t-1"
    keys = [sh.get_workflow_key("data", wf), sh.get_workflow_key("state", wf), sh.get_task_key(task, wf),
            sh.get_timer_key("metadata", wf, task), sh.get_timer_key("pending", wf),
            sh.get_workflow_key("tasks:failed", wf), sh.get_stream_key("task:permanently_failed", wf)]

    async def setup(retry=None, status="running"):
        definition = {"tasks": [{"id": task, "key": "fetch", "retry": retry or {}}]}
        await client.hset(sh.get_workflow_key("data", wf), "workflow", json.dumps(definition))
        await client.hset(sh.get_workflow_key("state", wf), "status", status)
        await client.hset(sh.get_task_key(task, wf), mapping={"retry_count": 0, "method": "http/get"})

    yield worker, client, wf, task, setup, sh
    # permanently_failed is a shared shard stream: only remove our entries
    stream = sh.get_stream_key("task:permanently_failed", wf)
    for msg_id, fields in await client.xrange(stream):
        if fields.get(b"workflow_id") == wf.encode():
            await client.xdel(stream, msg_id)
    await client.delete(*[k for k in keys if k != stream])
    await client.aclose()


def failure(wf, task, error, error_type="Exception", payload=None):
    data = {"task_id": task, "workflow_id": wf, "error": error, "error_type": error_type}
    if payload:
        data["task"] = payload
    return data


@needs_redis
class TestRetryWorker:
    """RetryWorker decides; only final failures reach the DependencyWorker."""

    @pytest.mark.asyncio
    async def test_transient_error_schedules_retry_with_original_payload(self, retry_env):
        worker, client, wf, task, setup, sh = retry_env
        await setup(retry={"max_retries": 3, "base_delay": 0.1})

        payload = json.dumps({"id": task, "params": {"inputs": {"a": 1}}})
        assert await worker._handle_task_failure(
            failure(wf, task, "HTTP client error: Cannot connect", payload=payload)) is True

        timer = await client.hgetall(sh.get_timer_key("metadata", wf, task))
        assert timer[b"timer_type"] == b"retry"
        assert timer[b"task_payload"].decode() == payload       # retried with the same inputs
        state = await client.hgetall(sh.get_task_key(task, wf))
        assert state[b"status"] == b"scheduled" and state[b"retry_count"] == b"1"

    @pytest.mark.asyncio
    async def test_a_task_that_completed_meanwhile_is_not_retried(self, retry_env):
        """It ran twice and the other run finished: its completion stands (a
        retry used to set it back and run it again)."""
        worker, client, wf, task, setup, sh = retry_env
        await setup(retry={"max_retries": 3, "base_delay": 0.1})
        await client.hset(sh.get_task_key(task, wf), "status", "completed")

        assert await worker._handle_task_failure(failure(wf, task, "HTTP 503 from x: down")) is True

        assert await client.hget(sh.get_task_key(task, wf), "status") == b"completed"
        assert not await client.exists(sh.get_timer_key("metadata", wf, task))
        assert not [f for _, f in await client.xrange(sh.get_stream_key("task:permanently_failed", wf))
                    if f.get(b"workflow_id") == wf.encode()]

    @pytest.mark.asyncio
    async def test_a_redelivered_failure_does_not_count_another_attempt(self, retry_env):
        from gleitzeit.core.timers import due_index_key
        worker, client, wf, task, setup, sh = retry_env
        await setup(retry={"max_retries": 3, "base_delay": 30})

        for _ in range(2):                    # the same failure message, delivered twice
            assert await worker._handle_task_failure(failure(wf, task, "HTTP 503 from x: down")) is True

        state = await client.hgetall(sh.get_task_key(task, wf))
        assert state[b"status"] == b"scheduled" and state[b"retry_count"] == b"1"      # it used to be 2
        timer = sh.get_timer_key("metadata", wf, task)
        index = due_index_key(sh.get_shard(wf))
        assert await client.zscore(index, timer) is not None                        # indexed with it
        assert await client.sismember(sh.get_timer_key("pending", wf), task)
        await client.zrem(index, timer)

    @pytest.mark.asyncio
    async def test_code_error_fails_permanently(self, retry_env):
        worker, client, wf, task, setup, sh = retry_env
        await setup(retry={"max_retries": 3})

        await worker._handle_task_failure(failure(
            wf, task, "[TASK_EXECUTION_FAILED] Python execution failed: ValueError: x",
            error_type="HandlerExecutionError"))

        assert await client.hget(sh.get_task_key(task, wf), "status") == b"failed"
        events = [f for _, f in await client.xrange(sh.get_stream_key("task:permanently_failed", wf))
                  if f.get(b"workflow_id") == wf.encode()]
        assert len(events) == 1 and events[0][b"task_id"] == task.encode()
        assert not await client.exists(sh.get_timer_key("metadata", wf, task))

    @pytest.mark.asyncio
    async def test_task_retry_settings_limit_attempts(self, retry_env):
        worker, client, wf, task, setup, sh = retry_env
        await setup(retry={"max_retries": 1})
        await client.hset(sh.get_task_key(task, wf), "retry_count", 1)   # already retried once

        await worker._handle_task_failure(failure(wf, task, "HTTP 503 from x: down"))

        assert await client.hget(sh.get_task_key(task, wf), "retry_decision") == b"max_attempts"

    @pytest.mark.asyncio
    async def test_failure_of_finished_workflow_is_recorded_not_retried(self, retry_env):
        worker, client, wf, task, setup, sh = retry_env
        await setup(status="failed")   # e.g. a parallel task failed first

        assert await worker._handle_task_failure(failure(wf, task, "HTTP 503")) is True

        assert not await client.exists(sh.get_timer_key("metadata", wf, task))
        assert await client.hget(sh.get_task_key(task, wf), "status") == b"failed"
        assert await client.sismember(sh.get_workflow_key("tasks:failed", wf), task)

    @pytest.mark.asyncio
    async def test_process_message_routes_streams(self, retry_env):
        worker, client, wf, task, setup, sh = retry_env
        await setup(retry={"max_retries": 2, "base_delay": 0.1})

        assert await worker.process_message("{shard:0}:task:failed", "1-0",
                                            failure(wf, task, "HTTP request timed out after 30s")) is True
        assert await client.exists(sh.get_timer_key("metadata", wf, task))
        assert await worker.process_message("{shard:0}:unknown", "1-0", {}) is True


@pytest.mark.parametrize("message,retryable", [
    ("[TASK_EXECUTION_FAILED] Python execution failed: ValueError: x", False),
    ("[TASK_PARAMETER_ERROR] missing code", False),
    ("[FILE_NOT_FOUND] File not found: /x", False),
    ("[PROVIDER_ERROR] Ollama API error (status 404): model 'x' not found", False),
    ("[PROVIDER_ERROR] Ollama API error (status 503): overloaded", True),
    ("[PROVIDER_NOT_AVAILABLE] Ollama service unavailable: circuit open", True),
    # words in the message no longer decide (it used to match "not found", "invalid")
    ("HTTP 503 from http://x/: <html>upstream not found</html>", True),
    ("HTTP client error: Cannot connect to host invalid-host:80", True),
    ("HTTP 404 from http://x/: missing", False),
    ("HTTP 429 from http://x/: slow down", True),
    ("HTTP request timed out after 30s", True),
    ("Task attempt lost: still running 900s after it started", True),
    ("vLLM API error (status 400): invalid request", False),
    ("[TASK_VALIDATION_FAILED] Assertion failed: big - total > 10", False),     # was retried 3 times
    ("[PROVIDER_ERROR] HTTP 404 from http://x/: not an expected status [200]", False),
    ("[PROVIDER_ERROR] HTTP 503 from http://x/: not an expected status [200]", True),
])
def test_retryable_by_error_code_and_status(message, retryable):
    service = StatelessRetryService(AsyncMock(), {})
    context = RetryContext(task_id="t", workflow_id="w", error_type="Exception",
                           error_msg=message, current_attempt=0)
    assert service._is_retryable_error(context) is retryable
