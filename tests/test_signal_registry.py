"""
Tests for Signal Registry Memory Leak Fix

Tests the implementation of individual Redis keys with TTL
to prevent memory leaks from orphaned signal registry entries.
"""

import asyncio
import json
import pytest
from conftest import TEST_DB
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
            redis_url="redis://localhost:6379",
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
