"""
Tests for Signal Registry Memory Leak Fix

Tests the implementation of individual Redis keys with TTL
to prevent memory leaks from orphaned signal registry entries.
"""

import asyncio
import json
import pytest
from conftest import TEST_DB, open_run, TEST_REDIS_URL
import pytest_asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime

# Import the workers we're testing
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
from gleitzeit.workers.signal_worker import SIGNALS_ANNOUNCED, SignalWorker
from gleitzeit.workers.base import WorkerConfig


class TestSignalRegistryTTL:
    """Test signal registry uses individual keys with TTL"""

    @pytest_asyncio.fixture
    async def redis_mock(self):
        """Create a mock Redis client with tracking"""
        mock = AsyncMock()

        # Track setex calls (registry entries)
        mock.setex_calls = []

        async def track_setex(key, ttl, value):
            mock.setex_calls.append({
                'key': key,
                'ttl': ttl,
                'value': value
            })
            return True

        mock.setex = track_setex

        # Mock xadd for signal streams
        async def mock_xadd(stream, data):
            return b"1234567890-0"

        mock.xadd = mock_xadd

        return mock

    @pytest_asyncio.fixture
    async def worker_config(self):
        """Create a worker config"""
        return WorkerConfig(
            worker_id="test-worker-1",
            worker_type="task_execution",
            consumer_group="test-group",
            redis_url=TEST_REDIS_URL,
            assigned_shards=[0, 1, 2, 3],
            max_concurrent=5,
            batch_size=10,
            block_timeout=5000,
            enabled_task_types=['all']
        )

    @pytest.mark.asyncio
    async def test_signal_registry_uses_setex_with_ttl(self, redis_mock, worker_config):
        """Test that signal emission uses SETEX with TTL instead of SADD"""

        # Mock the config loader to return default TTL
        with patch('gleitzeit.workers.task_execution_worker.load_config') as mock_load_config:
            mock_load_config.return_value = {
                'handlers': {
                    'signal': {
                        'config': {
                            'signal_registry_ttl': 3600
                        }
                    }
                }
            }

            worker = TaskExecutionWorker(worker_config)
            worker.redis = redis_mock
            worker.event_store = AsyncMock()  # normally created in on_initialize()

            # Emit a signal
            await worker._emit_signal(
                sender_workflow_id="workflow_123",
                signal_name="test_signal",
                payload={"data": "test"}
            )

            # Verify SETEX was called with correct parameters
            assert len(redis_mock.setex_calls) == 1
            call = redis_mock.setex_calls[0]

            # Check key format
            assert call['key'] == "signal:registry:workflow_123:test_signal"

            # Check TTL
            assert call['ttl'] == 3600

            # Check value
            assert call['value'] == "1"

    @pytest.mark.asyncio
    async def test_signal_registry_ttl_configurable(self, redis_mock, worker_config):
        """Test that TTL is loaded from config"""

        # Mock the config loader with custom TTL
        with patch('gleitzeit.workers.task_execution_worker.load_config') as mock_load_config:
            mock_load_config.return_value = {
                'handlers': {
                    'signal': {
                        'config': {
                            'signal_registry_ttl': 7200  # 2 hours
                        }
                    }
                }
            }

            worker = TaskExecutionWorker(worker_config)
            worker.redis = redis_mock
            worker.event_store = AsyncMock()  # normally created in on_initialize()

            # Emit a signal
            await worker._emit_signal(
                sender_workflow_id="workflow_456",
                signal_name="custom_signal",
                payload={"test": "data"}
            )

            # Verify custom TTL was used
            assert len(redis_mock.setex_calls) == 1
            call = redis_mock.setex_calls[0]
            assert call['ttl'] == 7200  # Custom TTL

    @pytest.mark.asyncio
    async def test_signal_registry_ttl_default_fallback(self, redis_mock, worker_config):
        """Test that TTL falls back to default (3600) if not configured"""

        # Mock the config loader with no TTL configured
        with patch('gleitzeit.workers.task_execution_worker.load_config') as mock_load_config:
            mock_load_config.return_value = {
                'handlers': {
                    'signal': {
                        'config': {}  # No TTL configured
                    }
                }
            }

            worker = TaskExecutionWorker(worker_config)
            worker.redis = redis_mock
            worker.event_store = AsyncMock()  # normally created in on_initialize()

            # Emit a signal
            await worker._emit_signal(
                sender_workflow_id="workflow_789",
                signal_name="default_signal",
                payload={}
            )

            # Verify default TTL (3600) was used
            assert len(redis_mock.setex_calls) == 1
            call = redis_mock.setex_calls[0]
            assert call['ttl'] == 3600  # Default fallback

    @pytest.mark.asyncio
    async def test_signal_registry_key_format(self, redis_mock, worker_config):
        """Test that registry keys use correct format"""

        with patch('gleitzeit.workers.task_execution_worker.load_config') as mock_load_config:
            mock_load_config.return_value = {
                'handlers': {
                    'signal': {
                        'config': {
                            'signal_registry_ttl': 3600
                        }
                    }
                }
            }

            worker = TaskExecutionWorker(worker_config)
            worker.redis = redis_mock
            worker.event_store = AsyncMock()  # normally created in on_initialize()

            # Test various signal names and workflow IDs
            test_cases = [
                ("wf_1", "signal_a"),
                ("workflow-123", "my:signal"),
                ("wf:with:colons", "signal_name"),
            ]

            for workflow_id, signal_name in test_cases:
                redis_mock.setex_calls.clear()

                await worker._emit_signal(
                    sender_workflow_id=workflow_id,
                    signal_name=signal_name,
                    payload={}
                )

                # Verify key format: signal:registry:workflow_id:signal_name
                expected_key = f"signal:registry:{workflow_id}:{signal_name}"
                assert redis_mock.setex_calls[0]['key'] == expected_key

    @pytest.mark.asyncio
    async def test_signal_ttl_loaded_once_at_init(self, redis_mock, worker_config):
        """Test that config is loaded once during initialization, not on every signal"""

        with patch('gleitzeit.workers.task_execution_worker.load_config') as mock_load_config:
            mock_load_config.return_value = {
                'handlers': {
                    'signal': {
                        'config': {
                            'signal_registry_ttl': 3600
                        }
                    }
                }
            }

            worker = TaskExecutionWorker(worker_config)
            worker.redis = redis_mock
            worker.event_store = AsyncMock()  # normally created in on_initialize()

            # Config should be loaded once during __init__
            assert mock_load_config.call_count == 1

            # Emit multiple signals
            for i in range(5):
                await worker._emit_signal(
                    sender_workflow_id=f"workflow_{i}",
                    signal_name=f"signal_{i}",
                    payload={}
                )

            # Config should still only be loaded once (not per signal)
            assert mock_load_config.call_count == 1


@pytest_asyncio.fixture
async def real_redis():
    """Redis database 15 (a running `gleitzeit serve` uses database 0)."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.mark.redis
class TestAnnouncedSignalsIndex:
    """The SignalWorker reads an index of announced signals instead of SCANning
    the whole keyspace twice a second (regression: ~1000s of SCAN calls/s)."""

    async def _emit(self, client, workflow, name):
        with patch('gleitzeit.workers.task_execution_worker.load_config') as cfg:
            cfg.return_value = {'handlers': {'signal': {'config': {'signal_registry_ttl': 60}}}}
            worker = TaskExecutionWorker(WorkerConfig(worker_id="te-t", worker_type="task_execution",
                                                      consumer_group="g"))
        worker.redis = client
        worker.event_store = AsyncMock()
        await open_run(client, workflow)            # a signal reaches a run that exists (core/run_guard.py)
        await worker._emit_signal(sender_workflow_id=workflow, signal_name=name, payload={})
        return f"signal:registry:{workflow}:{name}".encode()

    def _signal_worker(self, client):
        worker = SignalWorker(WorkerConfig(worker_id="sig-t", worker_type="signal", consumer_group="g"))
        worker.redis = client
        worker.event_store = AsyncMock()
        return worker

    @pytest.mark.asyncio
    async def test_emitted_signal_is_indexed(self, real_redis):
        key = await self._emit(real_redis, "wf-a", "ready")
        assert 0 < await real_redis.ttl(key) <= 60
        assert await real_redis.sismember(SIGNALS_ANNOUNCED, key)

    @pytest.mark.asyncio
    async def test_signal_without_waiter_stays_announced(self, real_redis):
        key = await self._emit(real_redis, "wf-a", "ready")
        await self._signal_worker(real_redis)._process_workflow_signals()
        assert await real_redis.exists(key) and await real_redis.sismember(SIGNALS_ANNOUNCED, key)

    @pytest.mark.asyncio
    async def test_expired_signal_leaves_the_index(self, real_redis):
        key = await self._emit(real_redis, "wf-a", "ready")
        await real_redis.delete(key)                       # TTL ran out
        await self._signal_worker(real_redis)._process_workflow_signals()
        assert not await real_redis.sismember(SIGNALS_ANNOUNCED, key)

    @pytest.mark.asyncio
    async def test_no_keyspace_scan(self, real_redis, monkeypatch):
        await self._emit(real_redis, "wf-a", "ready")
        scan = AsyncMock(side_effect=AssertionError("SCAN used"))
        monkeypatch.setattr(real_redis, "scan", scan)
        monkeypatch.setattr(real_redis, "scan_iter", scan)
        await self._signal_worker(real_redis)._process_workflow_signals()
        assert scan.call_count == 0


class _CrashAt:
    """A Redis client that fails at its n-th command - a worker dying there."""

    def __init__(self, client, n):
        self._client, self._left, self.crashed = client, n, False

    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if not callable(attr) or name.startswith("_"):
            return attr

        def call(*args, **kwargs):
            self._left -= 1
            if self._left == 0:
                self.crashed = True
                raise ConnectionError(f"worker died at {name}")
            return attr(*args, **kwargs)
        return call


@pytest.mark.redis
class TestSignalDeliveryCrashes:
    """Adversarial audit E04: the signal worker completed a waiting task in
    separate writes (unregister, status, announcement, mailbox). Dying between
    them left a task waiting that no signal reaches any more, or completed
    without the run hearing of it. Crash at every command, start again: the
    task ends completed (or failed, for a timeout) and announced exactly once."""

    WF = "wf-crash"

    async def _waiting(self, client, task_id, names, signal_type="wait", timeout=None):
        from gleitzeit.core.models import TaskResult, TaskStatus
        with patch('gleitzeit.workers.task_execution_worker.load_config') as cfg:
            cfg.return_value = {'handlers': {'signal': {'config': {'signal_registry_ttl': 60}}}}
            worker = TaskExecutionWorker(WorkerConfig(worker_id="te-t", worker_type="task_execution",
                                                      consumer_group="g"))
        worker.redis = client
        worker.event_store = AsyncMock()
        meta = {"signal_type": signal_type, "signal_names": names}
        if timeout:
            meta["timeout"] = timeout
        await worker.emit_task_waiting(task_id, self.WF, TaskResult(
            task_id=task_id, status=TaskStatus.WAITING, metadata=meta))
        return worker

    def _signal_worker(self, client):
        worker = SignalWorker(WorkerConfig(worker_id="sig-t", worker_type="signal", consumer_group="g"))
        worker.redis = client
        worker.event_store = AsyncMock()
        return worker

    async def _outcome(self, client, task_id, stream):
        from gleitzeit.core.sharding import default_sharding as ks
        status = await client.hget(ks.get_task_key(task_id, self.WF).encode(), b"status")
        sent = [m for _, m in await client.xrange(ks.get_stream_key(stream, self.WF).encode())
                if m[b"task_id"] == task_id.encode()]
        return (status or b"").decode(), len(sent)

    async def _each_crash(self, client, setup, act, check):
        for n in range(1, 60):
            await client.flushdb()
            await setup()
            crashing = _CrashAt(client, n)
            await act(crashing)
            if not crashing.crashed:
                assert n > 3, "the crash points were not reached"
                return
            await act(client)                                  # the next worker, or the next pass
            await act(client)
            await check(n)
        raise AssertionError("never finished without a crash")

    @pytest.mark.asyncio
    async def test_a_signal_completes_its_waiter_once_wherever_the_worker_dies(self, real_redis):
        async def setup():
            await open_run(real_redis, self.WF)
            await self._waiting(real_redis, "w1", ["go"])
            await self._waiting(real_redis, "w2", ["go"])
            worker = await self._waiting(real_redis, "w3", ["go", "other"], "wait_all")
            await worker._emit_signal(sender_workflow_id=self.WF, signal_name="go", payload={"x": 1})

        async def act(client):
            await self._signal_worker(client)._process_workflow_signals()

        async def check(n):
            for task in ("w1", "w2"):
                assert await self._outcome(real_redis, task, "task:completed") == ("completed", 1), (n, task)
            # wait_all: "go" is recorded, the task still waits for "other"
            from gleitzeit.core.sharding import default_sharding as ks
            assert await self._outcome(real_redis, "w3", "task:completed") == ("waiting", 0), n
            meta = await real_redis.hget(ks.get_signal_key("metadata", self.WF, "w3").encode(), b"received")
            assert meta and json.loads(meta) == {"go": {"x": 1}}, n
            assert await real_redis.sismember(ks.get_signal_key("waiters", self.WF, "other"), "w3"), n
            assert not await real_redis.smembers(ks.get_signal_key("waiters", self.WF, "go")), n
            stream = ks.get_workflow_key("signals", self.WF).encode()
            assert not await real_redis.xrange(stream), n         # delivered: out of the mailbox

        await self._each_crash(real_redis, setup, act, check)

    @pytest.mark.asyncio
    async def test_a_timeout_fails_its_waiter_once_wherever_the_worker_dies(self, real_redis):
        from gleitzeit.core.sharding import default_sharding as ks

        async def setup():
            await open_run(real_redis, self.WF)
            await self._waiting(real_redis, "t1", ["never"], timeout=0.01)
            await asyncio.sleep(0.02)

        async def act(client):
            await self._signal_worker(client)._check_signal_timeouts()

        async def check(n):
            assert await self._outcome(real_redis, "t1", "task:failed") == ("failed", 1), n
            assert not await real_redis.smembers(ks.get_signal_key("waiters", self.WF, "never")), n

        await self._each_crash(real_redis, setup, act, check)


@pytest.mark.redis
class TestSignalRegistrationRace:
    """Adversarial audit E04 (registration): a signal delivered while its waiter
    registers, and a task cancelled (or completed) while its signal/wait handler
    ran - the registration came after and set it back to waiting: the cancel
    was lost, the task waited forever."""

    WF = "wf-reg-race"

    def _worker(self, client):
        with patch('gleitzeit.workers.task_execution_worker.load_config') as cfg:
            cfg.return_value = {'handlers': {'signal': {'config': {'signal_registry_ttl': 60}}}}
            worker = TaskExecutionWorker(WorkerConfig(worker_id="te-r", worker_type="task_execution",
                                                      consumer_group="g"))
        worker.redis = client
        worker.event_store = AsyncMock()
        return worker

    async def _register(self, client, task_id):
        from gleitzeit.core.models import TaskResult, TaskStatus
        worker = self._worker(client)
        await worker.emit_task_waiting(task_id, self.WF, TaskResult(
            task_id=task_id, status=TaskStatus.WAITING, metadata={"signal_type": "wait", "signal_names": ["go"]}))
        return worker

    @pytest.mark.asyncio
    @pytest.mark.parametrize("final", ["cancelled", "completed"])
    async def test_a_task_that_ended_while_its_handler_ran_is_not_registered(self, real_redis, final):
        from gleitzeit.core.sharding import default_sharding as ks
        await open_run(real_redis, self.WF)
        await real_redis.hset(ks.get_task_key("t1", self.WF), "status", final)
        await self._register(real_redis, "t1")
        assert (await real_redis.hget(ks.get_task_key("t1", self.WF), "status")).decode() == final
        assert not await real_redis.smembers(ks.get_signal_key("waiters", self.WF, "go"))
        assert not await real_redis.exists(ks.get_signal_key("metadata", self.WF, "t1"))

    @pytest.mark.asyncio
    async def test_a_signal_racing_the_registration_completes_the_task_once(self, real_redis):
        """Registration and delivery interleaved in many orders: the task ends
        completed exactly once (or waits with the signal still in its mailbox,
        delivered on the next pass)."""
        import random
        from gleitzeit.core.sharding import default_sharding as ks
        for round_ in range(40):
            await real_redis.flushdb()
            await open_run(real_redis, self.WF)
            await real_redis.hset(ks.get_task_key("t1", self.WF), "status", "running")
            sender = self._worker(real_redis)                           # sends; waits for nothing
            signal_worker = SignalWorker(WorkerConfig(worker_id="sig-r", worker_type="signal", consumer_group="g"))
            signal_worker.redis, signal_worker.event_store = real_redis, AsyncMock()

            async def register():
                await asyncio.sleep(random.random() * 0.003)
                await self._register(real_redis, "t1")

            async def signal():
                await asyncio.sleep(random.random() * 0.003)
                await sender._emit_signal(sender_workflow_id=self.WF, signal_name="go", payload={})
                await signal_worker._process_workflow_signals()
            await asyncio.gather(register(), signal())
            await signal_worker._process_workflow_signals()             # the next pass
            status = (await real_redis.hget(ks.get_task_key("t1", self.WF), "status")).decode()
            sent = [m for _, m in await real_redis.xrange(ks.get_stream_key("task:completed", self.WF))
                    if m[b"task_id"] == b"t1"]
            waiters = await real_redis.smembers(ks.get_signal_key("waiters", self.WF, "go"))
            assert (status, len(sent), waiters) == ("completed", 1, set()), (round_, status, len(sent), waiters)
