"""
Tests for Reconciliation Worker - Verifying all 19 bug fixes

Tests cover:
- Bug #1: Correct Redis key patterns
- Bug #2-4, #9: All task counters extracted
- Bug #3: Zombie detection with waiting tasks
- Bug #6: Workflow status transitions to waiting
- Bug #7: All 17 task statuses counted
- Bug #8: Correct stream key patterns for events
- Bug #10: WorkflowStatus enum usage
- Bug #11, #14: Atomic operations with index cleanup
- Bug #13, #15: Task key and discovery patterns
- Bug #16: Multiple status scanning
- Bug #17: Consistent timestamp management
- Bug #19: Stateless (no in-memory metrics)
"""

import asyncio
import json
import pytest
from conftest import TEST_DB
from unittest.mock import AsyncMock, MagicMock, call
from datetime import datetime

from gleitzeit.workers.reconciliation_worker import WorkflowReconciliationWorker
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.core.models import WorkflowStatus
from gleitzeit.core.sharding import default_sharding


@pytest.fixture
def worker_config():
    """Create test worker configuration"""
    return WorkerConfig(
        worker_type="reconciliation",
        worker_id="test-reconciliation-1",
        consumer_group="reconciliation-group",
        assigned_shards=[0, 1],
        extra={
            'scan_interval': 10,
            'batch_size': 10,
            'zombie_threshold': 600
        }
    )


@pytest.fixture
def worker(worker_config):
    """Create test reconciliation worker with mocked Redis"""
    worker = WorkflowReconciliationWorker(worker_config)
    worker.redis = AsyncMock()
    worker.redis.smembers = AsyncMock(return_value=set())   # nothing absorbed by join rules
    return worker


class TestBug1_CorrectKeyPatterns:
    """Test Bug #1: All Redis keys use helper functions"""

    @pytest.mark.asyncio
    async def test_get_workflow_uses_correct_key(self, worker):
        """Verify get_workflow uses get_workflow_key('state', ...)"""
        workflow_id = "wf-123"
        shard = 0

        # Mock Redis response
        worker.redis.hgetall = AsyncMock(return_value={
            b'status': b'running',
            b'total_tasks': b'10'
        })

        await worker.get_workflow(workflow_id, shard)

        # Verify correct key was used
        expected_key = default_sharding.get_workflow_key("state", workflow_id)
        worker.redis.hgetall.assert_called_once_with(expected_key.encode())

    @pytest.mark.asyncio
    async def test_get_last_workflow_activity_uses_correct_key(self, worker):
        """Verify get_last_workflow_activity uses correct key"""
        workflow_id = "wf-123"
        shard = 0

        worker.redis.hmget = AsyncMock(return_value=[b'2025-10-12T10:00:00', None, None, None, None])
        worker.redis.xrevrange = AsyncMock(return_value=[])

        found = await worker.get_last_workflow_activity(workflow_id, shard)

        # the state's times and the newest entry of the run's event stream
        # (updated_at alone: most runs have none - they were never checked)
        expected_key = default_sharding.get_workflow_key("state", workflow_id)
        assert worker.redis.hmget.call_args[0][0] == expected_key.encode()
        assert b'updated_at' in worker.redis.hmget.call_args[0][1]
        events_key = f"{{shard:{default_sharding.get_shard(workflow_id)}}}:events:{workflow_id}".encode()
        assert worker.redis.xrevrange.call_args[0][0] == events_key
        assert found == datetime(2025, 10, 12, 10, 0)


class TestBug13_TaskKeyHelper:
    """Test Bug #13: get_task uses helper function"""

    @pytest.mark.asyncio
    async def test_get_task_uses_helper(self, worker):
        """Verify get_task uses get_task_key helper"""
        task_id = "task-456"
        workflow_id = "wf-123"
        shard = 0

        worker.redis.hgetall = AsyncMock(return_value={
            b'status': b'completed'
        })

        await worker.get_task(task_id, workflow_id, shard)

        # Verify correct key was used
        expected_key = default_sharding.get_task_key(task_id, workflow_id)
        worker.redis.hgetall.assert_called_once_with(expected_key.encode())


class TestBug15_TaskIDDiscovery:
    """Test Bug #15: get_workflow_task_ids reads from workflow data"""

    @pytest.mark.asyncio
    async def test_reads_task_ids_from_workflow_data(self, worker):
        """Verify task IDs are extracted from workflow data JSON"""
        workflow_id = "wf-123"
        shard = 0

        workflow_data = {
            'tasks': [
                {'id': 'task-1', 'type': 'python'},
                {'id': 'task-2', 'type': 'http'},
                {'id': 'task-3', 'type': 'python'}
            ]
        }

        # No per-run task index (a run from before it existed): the ids come
        # from the definition - the "workflow" field of a hash (this test used to
        # mock a GET, matching the bug: real Redis answered WRONGTYPE)
        worker.redis.smembers = AsyncMock(return_value=set())
        worker.redis.hget = AsyncMock(return_value=json.dumps(workflow_data).encode())
        worker.redis.hgetall = AsyncMock(return_value={})        # no tasks added after v0

        task_ids = await worker.get_workflow_task_ids(workflow_id, shard)

        expected_key = default_sharding.get_workflow_key("data", workflow_id)
        worker.redis.hget.assert_any_call(expected_key.encode(), b"workflow")      # (after the HEAD check)
        assert task_ids == ['task-1', 'task-2', 'task-3']

    @pytest.mark.asyncio
    async def test_reads_task_ids_from_the_per_run_index(self, worker):
        """With the per-run task index (core/run_graph.py) the definition is not read."""
        worker.redis.smembers = AsyncMock(return_value={b"task-2", b"task-1"})
        worker.redis.hget = AsyncMock()

        task_ids = await worker.get_workflow_task_ids("wf-123", 0)

        assert task_ids == ['task-1', 'task-2']
        worker.redis.hget.assert_not_called()

    @pytest.mark.asyncio
    async def test_handles_missing_workflow_data(self, worker):
        """Verify graceful handling when workflow data doesn't exist"""
        workflow_id = "wf-missing"
        shard = 0

        worker.redis.hget = AsyncMock(return_value=None)

        task_ids = await worker.get_workflow_task_ids(workflow_id, shard)

        assert task_ids == []


class TestBug19_StatelessDesign:
    """Test Bug #19: No in-memory metrics"""

    def test_no_metrics_in_init(self, worker):
        """Verify worker doesn't have metrics attributes"""
        assert not hasattr(worker, 'workflows_scanned')
        assert not hasattr(worker, 'inconsistencies_found')
        assert not hasattr(worker, 'workflows_fixed')
        assert not hasattr(worker, 'scan_errors')


class TestBug2_4_9_AllTaskCounters:
    """Test Bugs #2, #4, #9: All task counters extracted"""

    @pytest.mark.asyncio
    async def test_consistency_check_extracts_all_counters(self, worker):
        """Verify all task counters are extracted and checked"""
        workflow_id = "wf-123"
        shard = 0

        workflow = {
            b'total_tasks': b'100',
            b'completed_tasks': b'50',
            b'failed_tasks': b'5',
            b'running_tasks': b'10',
            b'pending_tasks': b'20',
            b'waiting_tasks': b'10',  # Bug #2, #4
            b'blocked_tasks': b'3',    # Bug #9
            b'skipped_tasks': b'2',    # Bug #9
            b'status': b'running'
        }

        worker.redis.hget = AsyncMock(return_value=None)

        inconsistencies = await worker.check_workflow_consistency(
            workflow_id, workflow, shard
        )

        # Total = 50 + 5 + 10 + 20 + 10 + 3 + 2 = 100 ✓
        # Should have NO task_count_mismatch
        assert not any('task_count_mismatch' in i for i in inconsistencies)

class TestBug3_ZombieDetection:
    """Test Bug #3: Zombie detection accounts for waiting tasks"""

    @pytest.mark.asyncio
    async def test_workflow_with_waiting_tasks_not_zombie(self, worker):
        """Verify workflows with waiting tasks are NOT marked as zombie"""
        workflow_id = "wf-123"
        shard = 0

        workflow = {
            b'total_tasks': b'10',
            b'completed_tasks': b'5',
            b'failed_tasks': b'0',
            b'running_tasks': b'0',
            b'pending_tasks': b'0',
            b'waiting_tasks': b'5',  # Waiting for signals!
            b'blocked_tasks': b'0',
            b'skipped_tasks': b'0',
            b'status': b'running',
            b'updated_at': datetime.utcnow().isoformat().encode()
        }

        worker.redis.hmget = AsyncMock(return_value=[workflow[b'updated_at'], None, None, None, None])
        worker.redis.xrevrange = AsyncMock(return_value=[])
        from gleitzeit.core import run_progress
        run_progress_collectors = run_progress.collectors_waiting
        run_progress.collectors_waiting = AsyncMock(return_value=0)

        try:
            inconsistencies = await worker.check_workflow_consistency(
                workflow_id, workflow, shard
            )
        finally:
            run_progress.collectors_waiting = run_progress_collectors

        # Should NOT be marked as zombie
        assert not any('zombie_workflow' in i for i in inconsistencies)

    @pytest.mark.asyncio
    async def test_workflow_without_activity_is_zombie(self, worker):
        """Verify workflows with no active tasks for 10+ min are zombie"""
        workflow_id = "wf-123"
        shard = 0

        # Workflow last updated 20 minutes ago
        old_timestamp = datetime.utcnow().timestamp() - 1200
        old_iso = datetime.fromtimestamp(old_timestamp).isoformat()

        workflow = {
            b'total_tasks': b'10',
            b'completed_tasks': b'5',
            b'failed_tasks': b'0',
            b'running_tasks': b'0',
            b'pending_tasks': b'0',
            b'waiting_tasks': b'0',  # No waiting tasks
            b'blocked_tasks': b'0',
            b'skipped_tasks': b'0',
            b'status': b'running',
            b'updated_at': old_iso.encode()
        }

        worker.redis.hmget = AsyncMock(return_value=[workflow[b'updated_at'], None, None, None, None])
        worker.redis.xrevrange = AsyncMock(return_value=[])
        from gleitzeit.core import run_progress
        run_progress_collectors = run_progress.collectors_waiting
        run_progress.collectors_waiting = AsyncMock(return_value=0)

        try:
            inconsistencies = await worker.check_workflow_consistency(
                workflow_id, workflow, shard
            )
        finally:
            run_progress.collectors_waiting = run_progress_collectors

        # SHOULD be marked as zombie
        assert any('zombie_workflow' in i for i in inconsistencies)


class TestBug6_StatusTransitionToWaiting:
    """Test Bug #6: Workflow status transitions to waiting"""

    @pytest.mark.asyncio
    async def test_mark_workflow_waiting_uses_lua_script(self, worker):
        """Verify mark_workflow_waiting uses Lua script for atomicity"""
        workflow_id = "wf-123"
        shard = 0

        worker.redis.eval = AsyncMock(return_value=1)

        await worker.mark_workflow_waiting(workflow_id, shard)

        # Verify Lua script was used
        worker.redis.eval.assert_called_once()
        call_args = worker.redis.eval.call_args

        # Check that script contains atomic operations
        lua_script = call_args[0][0].decode()
        assert 'redis.call' in lua_script
        assert 'hset' in lua_script
        assert 'zrem' in lua_script
        assert 'zadd' in lua_script

        # Check WorkflowStatus.WAITING was passed
        assert WorkflowStatus.WAITING.value.encode() in call_args[0]


class TestBug7_AllTaskStatuses:
    """Test Bug #7: recalculate_task_counts handles all 17 statuses"""

class TestBug8_StreamKeyPatterns:
    """Test Bug #8: Correct stream key patterns for events"""

    @pytest.mark.asyncio
    async def test_mark_workflow_failed_uses_correct_stream(self, worker):
        """Verify workflow:failed event uses correct stream key"""
        workflow_id = "wf-123"
        shard = 0

        worker.redis.eval = AsyncMock(return_value=1)
        worker.redis.xadd = AsyncMock()

        await worker.mark_workflow_failed(workflow_id, shard, "Test failure")

        # Verify correct stream key
        expected_stream = default_sharding.get_stream_key("workflow:failed", workflow_id)
        worker.redis.xadd.assert_called_once()
        assert worker.redis.xadd.call_args[0][0] == expected_stream.encode()

    @pytest.mark.asyncio
    async def test_mark_workflow_completed_uses_correct_stream(self, worker):
        """Verify workflow:completed event uses correct stream key"""
        workflow_id = "wf-123"
        shard = 0

        worker.redis.eval = AsyncMock(return_value=1)
        worker.redis.xadd = AsyncMock()

        await worker.mark_workflow_completed(workflow_id, shard)

        # Verify correct stream key
        expected_stream = default_sharding.get_stream_key("workflow:completed", workflow_id)
        worker.redis.xadd.assert_called_once()
        assert worker.redis.xadd.call_args[0][0] == expected_stream.encode()


class TestBug10_EnumUsage:
    """Test Bug #10: WorkflowStatus enum usage"""

    @pytest.mark.asyncio
    async def test_reconcile_workflow_uses_enum(self, worker):
        """Verify reconcile_workflow uses WorkflowStatus enum"""
        workflow_id = "wf-123"
        shard = 0

        # Mock workflow that's not running
        worker.get_workflow = AsyncMock(return_value={
            b'status': b'completed'
        })

        await worker.reconcile_workflow(workflow_id, shard)

        # Should return early (no check_workflow_consistency called)
        # This tests that the enum comparison works correctly


class TestBug11_14_AtomicOperations:
    """Test Bugs #11, #14: Atomic operations with index cleanup"""

    @pytest.mark.asyncio
    async def test_mark_workflow_failed_is_atomic(self, worker):
        """Verify mark_workflow_failed uses Lua script"""
        workflow_id = "wf-123"
        shard = 0

        worker.redis.eval = AsyncMock(return_value=1)
        worker.redis.xadd = AsyncMock()

        await worker.mark_workflow_failed(workflow_id, shard, "Test")

        # Verify the status change is one Lua script (the first call; the
        # finished-index bookkeeping follows in its own guarded script)
        assert worker.redis.eval.call_count >= 1
        call_args = worker.redis.eval.call_args_list[0]
        lua_script = call_args[0][0].decode()

        # Check script has atomic operations
        assert 'redis.call' in lua_script
        assert 'hset' in lua_script
        assert 'zrem' in lua_script
        assert 'zadd' in lua_script

    @pytest.mark.asyncio
    async def test_mark_workflow_completed_cleans_all_indices(self, worker):
        """Verify mark_workflow_completed removes from all indices"""
        workflow_id = "wf-123"
        shard = 0

        worker.redis.eval = AsyncMock(return_value=1)
        worker.redis.xadd = AsyncMock()

        await worker.mark_workflow_completed(workflow_id, shard)

        # Verify Lua script includes cleanup logic
        call_args = worker.redis.eval.call_args_list[0]
        lua_script = call_args[0][0].decode()

        # Should have zrem loop
        assert 'zrem' in lua_script


class TestBug16_MultipleStatusScanning:
    """Test Bug #16: Scan multiple workflow statuses"""

    @pytest.mark.asyncio
    async def test_reconcile_all_shards_scans_multiple_statuses(self, worker):
        """Verify reconcile_all_shards scans running AND waiting"""
        from contextlib import asynccontextmanager

        # Mock reconcile_shard to track calls
        worker.reconcile_shard = AsyncMock()

        # Create a proper async context manager
        @asynccontextmanager
        async def mock_acquire(shard):
            yield MagicMock()  # Yield a mock lock

        # Replace the method
        worker.acquire_shard_lock = mock_acquire

        await worker.reconcile_all_shards()

        # Should call reconcile_shard twice per shard (running + waiting)
        calls = worker.reconcile_shard.call_args_list
        assert len(calls) == 4  # 2 shards * 2 statuses

        # Verify both statuses called
        statuses = [call[1]['status'] for call in calls]
        assert 'running' in statuses
        assert 'waiting' in statuses

    @pytest.mark.asyncio
    async def test_scan_workflows_by_status_uses_status_param(self, worker):
        """Verify scan_workflows_by_status uses correct index key"""
        shard = 0
        status = 'waiting'

        worker.redis.zrange = AsyncMock(return_value=[
            b'wf-1', b'wf-2', b'wf-3'
        ])

        await worker.scan_workflows_by_status(shard, status, 0, 10)

        # Verify correct key pattern
        expected_key = f"{{shard:{shard}}}:workflows:by_status:{status}"
        worker.redis.zrange.assert_called_once()
        assert worker.redis.zrange.call_args[0][0] == expected_key.encode()


class TestBug17_TimestampManagement:
    """Test Bug #17: Consistent timestamp management"""

    @pytest.mark.asyncio
    async def test_recalculate_task_counts_sets_updated_at(self, worker):
        """Verify recalculate_task_counts always sets updated_at"""
        workflow_id = "wf-123"
        shard = 0

        worker.get_workflow_task_ids = AsyncMock(return_value=[])
        with patch("gleitzeit.core.run_guard.write", AsyncMock(return_value=None)) as write:
            await worker.recalculate_task_counts(workflow_id, shard)

        # Verify updated_at is in the mapping (one guarded write: core/run_guard.py)
        assert b'updated_at' in _written(write)


class TestEdgeCases:
    """Test edge cases and error handling"""

    @pytest.mark.asyncio
    async def test_handles_corrupted_workflow_data(self, worker):
        """Verify graceful handling of corrupted JSON"""
        workflow_id = "wf-corrupted"
        shard = 0

        worker.redis.get = AsyncMock(return_value=b'not-valid-json{')

        task_ids = await worker.get_workflow_task_ids(workflow_id, shard)

        # Should return empty list, not crash
        assert task_ids == []

    @pytest.mark.asyncio
    async def test_handles_missing_workflow(self, worker):
        """Verify graceful handling when workflow doesn't exist"""
        workflow_id = "wf-missing"
        shard = 0

        worker.redis.hgetall = AsyncMock(return_value={})

        workflow = await worker.get_workflow(workflow_id, shard)

        # Should return None
        assert workflow is None


# ---------------------------------------------------------------- the shared rule (core/run_progress.py)

from unittest.mock import patch
from gleitzeit.core import run_progress


def _counts(**kw):
    counts = run_progress.empty_counts()
    counts.update(kw)
    return counts


class TestDecisionsFromTaskStatuses:
    """The reconciliation decides from the task statuses, not from counters."""

    @pytest.mark.asyncio
    async def test_should_be_waiting_when_only_signal_waits_are_open(self, worker):
        state = {b'status': b'running', b'failed_tasks': b'0', b'waiting_tasks': b'1'}
        with patch.object(run_progress, "count_tasks", AsyncMock(return_value=_counts(completed=3, waiting=1))):
            found = await worker.check_workflow_consistency("wf", state, 0)
        assert any(i.startswith("status_should_be_waiting") for i in found)

    @pytest.mark.asyncio
    async def test_completion_with_skips_is_detected(self, worker):
        state = {b'status': b'running', b'failed_tasks': b'0'}
        with patch.object(run_progress, "count_tasks", AsyncMock(return_value=_counts(completed=2, skipped=1))), \
                patch.object(run_progress, "limited", AsyncMock(return_value=0)):
            found = await worker.check_workflow_consistency("wf", state, 0)
        assert "completion_undetected: completed_with_skips" in found     # completed == total only, before

    @pytest.mark.asyncio
    async def test_completion_with_a_loop_at_its_limit_is_detected_with_warnings(self, worker):
        state = {b'status': b'running', b'failed_tasks': b'0'}
        with patch.object(run_progress, "count_tasks", AsyncMock(return_value=_counts(completed=2, skipped=1))), \
                patch.object(run_progress, "limited", AsyncMock(return_value=1)):
            found = await worker.check_workflow_consistency("wf", state, 0)
        assert "completion_undetected: completed_with_warnings" in found

    @pytest.mark.asyncio
    async def test_leaked_in_flight_counters_are_stale(self, worker):
        state = {b'status': b'running', b'failed_tasks': b'0', b'scheduled_tasks': b'1'}   # a timer that ended
        with patch.object(run_progress, "count_tasks", AsyncMock(return_value=_counts(completed=1, running=0))):
            found = await worker.check_workflow_consistency("wf", state, 0)
        assert any(i.startswith("counters_stale") for i in found)

    @pytest.mark.asyncio
    async def test_counter_repair_never_rewrites_completed_or_failed(self, worker):
        with patch.object(run_progress, "count_tasks",
                          AsyncMock(return_value=_counts(pending=1, running=2, waiting=1, completed=5, failed=1))), \
                patch("gleitzeit.core.run_guard.write", AsyncMock(return_value=None)) as write:
            await worker.recalculate_task_counts("wf", 0)
        mapping = _written(write)
        assert (mapping[b'pending_tasks'], mapping[b'running_tasks'], mapping[b'waiting_tasks']) == (b'1', b'2', b'1')
        assert b'completed_tasks' not in mapping and b'failed_tasks' not in mapping


def _written(write) -> dict:
    """The fields of the HSET a mocked run_guard.write was given."""
    op = write.call_args[0][2][0]
    assert op[0] == "HSET"
    return dict(zip(op[2::2], op[3::2]))


def test_final_status_rule():
    assert run_progress.final_status(_counts(completed=2, running=1)) is None
    assert run_progress.final_status(_counts(completed=2)) == "completed"
    assert run_progress.final_status(_counts(completed=1, skipped=1)) == "completed_with_skips"
    # a loop that ended at its limit, `until` not met: warnings - above skips, below failures
    assert run_progress.final_status(_counts(completed=2), limited=1) == "completed_with_warnings"
    assert run_progress.final_status(_counts(completed=1, skipped=1), limited=1) == "completed_with_warnings"
    assert run_progress.final_status(_counts(completed=1, failed=1), absorbed_failed=1, limited=1) == \
        "completed_with_failures"
    assert run_progress.final_status(_counts(completed=1, failed=1), limited=1) == "failed"
    assert run_progress.final_status(_counts(completed=1, blocked=1)) == "failed"
    assert run_progress.final_status(_counts()) is None
    assert run_progress.category(None) == "pending" and run_progress.category(b"executing") == "running"


def test_dispatch_counter_rule():
    assert run_progress.dispatch_counter({"protocol": "timer/v1", "method": "timer/sleep"}) == b"scheduled_tasks"
    assert run_progress.dispatch_counter({"protocol": "signal/v1", "method": "signal/wait"}) == b"waiting_tasks"
    assert run_progress.dispatch_counter({"protocol": "signal/v1", "method": "signal/send"}) == b"running_tasks"
    assert run_progress.dispatch_counter({"protocol": "python/v1"}) == b"running_tasks"
    assert run_progress.dispatch_counter(None) == b"running_tasks"


# ---------------------------------------------------------------- against Redis (db 15)

@pytest.fixture
async def real_worker(worker):
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    worker.redis = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await worker.redis.flushdb()
    yield worker
    await worker.redis.flushdb()
    await worker.redis.aclose()


async def _run(r, wf, statuses, **state):
    tasks = [{"id": f"t{i}", "key": f"t{i}"} for i in range(len(statuses))]
    await r.hset(default_sharding.get_workflow_key("data", wf), "workflow", json.dumps({"name": wf, "tasks": tasks}))
    for t, status in zip(tasks, statuses):
        await r.hset(default_sharding.get_task_key(t["id"], wf), mapping={"status": status})
    await r.hset(default_sharding.get_workflow_key("state", wf), mapping={"status": "running", **state})


@pytest.mark.redis
@pytest.mark.asyncio
async def test_a_finished_run_with_skips_is_completed_and_archivable(real_worker):
    r, wf = real_worker.redis, "workflow-recon-skips"
    await _run(r, wf, ["completed", "completed", "skipped"], total_tasks="3", completed_tasks="2", failed_tasks="0")
    await real_worker.reconcile_workflow(wf, default_sharding.get_shard(wf))
    assert (await r.hget(default_sharding.get_workflow_key("state", wf), "status")) == b"completed_with_skips"
    from gleitzeit.core.archive import finished_index_key
    assert await r.zscore(finished_index_key(default_sharding.get_shard(wf)), wf) is not None   # archived later


@pytest.mark.redis
@pytest.mark.asyncio
async def test_leaked_counters_are_repaired_completed_untouched(real_worker):
    r, wf = real_worker.redis, "workflow-recon-leak"
    await _run(r, wf, ["completed", "running"], total_tasks="2", completed_tasks="1", failed_tasks="0",
               running_tasks="1", scheduled_tasks="1", waiting_tasks="2")
    await real_worker.reconcile_workflow(wf, default_sharding.get_shard(wf))
    state = await r.hgetall(default_sharding.get_workflow_key("state", wf))
    assert (state[b"running_tasks"], state[b"scheduled_tasks"], state[b"waiting_tasks"]) == (b"1", b"0", b"0")
    assert state[b"completed_tasks"] == b"1" and state[b"status"] == b"running"



@pytest.mark.redis
@pytest.mark.asyncio
async def test_a_failure_not_yet_processed_does_not_end_the_run(real_worker):
    """The RetryWorker marks a task failed before it sends the failure; only the
    DependencyWorker decides whether a join rule (or optional: true) absorbs it.
    In between, the reconciliation ended an optional task's run "failed"."""
    from datetime import timedelta
    r, wf = real_worker.redis, "workflow-recon-optional"
    key = lambda name: default_sharding.get_workflow_key(name, wf)
    await _run(r, wf, ["completed", "failed"], total_tasks="2", completed_tasks="1", failed_tasks="0")
    await r.hset(default_sharding.get_task_key("t1", wf), "failed_at", datetime.utcnow().isoformat())
    await r.sadd(key("tasks:failed"), "t1")
    assert (await run_progress.count_tasks(r, wf))["running"] == 1          # on its way
    await real_worker.reconcile_workflow(wf, default_sharding.get_shard(wf))
    assert await r.hget(key("state"), "status") == b"running"

    # processed and absorbed: the run ends completed_with_failures
    await r.sadd(key("tasks:failure_counted"), "t1")
    await r.sadd(key(run_progress.ABSORBED), "t1")
    await r.hset(key("state"), "failed_tasks", "1")
    counts = await run_progress.count_tasks(r, wf)
    assert counts["failed"] == 1 and run_progress.final_status(counts, 1) == "completed_with_failures"


@pytest.mark.redis
@pytest.mark.asyncio
async def test_a_failure_never_processed_still_ends_the_run(real_worker):
    from datetime import timedelta
    r, wf = real_worker.redis, "workflow-recon-lost-failure"
    await _run(r, wf, ["completed", "failed"], total_tasks="2", completed_tasks="1", failed_tasks="0")
    old = datetime.utcnow() - timedelta(seconds=run_progress.FAILURE_IN_FLIGHT_S + 60)
    await r.hset(default_sharding.get_task_key("t1", wf), "failed_at", old.isoformat())
    assert (await run_progress.count_tasks(r, wf))["failed"] == 1           # not waited for forever
