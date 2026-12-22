"""
Tests for P0 ACK/NACK fixes - ensuring tasks don't silently fail
"""

import asyncio
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime

from gleitzeit.core import pause
from gleitzeit.core.sharding import default_sharding
from gleitzeit.workers.base import BaseWorker, WorkerConfig
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker, _START
from gleitzeit.workers.dependency_worker import DependencyWorker


class TestACKPatternFixes:
    """Test that messages are only ACK'd on success"""

    @pytest.mark.asyncio
    async def test_successful_message_is_acked(self):
        """Test that successfully processed messages are ACK'd"""

        # Create a test worker that succeeds
        class SuccessWorker(BaseWorker):
            async def on_initialize(self):
                pass

            def get_base_streams(self):
                return ["test:stream"]

            async def process_message(self, stream, message_id, data):
                # Simulate successful processing
                return True

        config = WorkerConfig(
            worker_type="test",
            worker_id="test-1",
            consumer_group="test-group"
        )

        worker = SuccessWorker(config)
        worker.redis = AsyncMock()
        worker.redis.xack = AsyncMock()

        # Process a message
        await worker._process_with_semaphore(
            "test:stream",
            "123-0",
            {b"test": b"data"}
        )

        # Should ACK the message
        worker.redis.xack.assert_called_once()
        assert worker.messages_processed == 1
        assert worker.messages_failed == 0

    @pytest.mark.asyncio
    async def test_failed_message_not_acked(self):
        """Test that failed messages are NOT ACK'd"""

        # Create a test worker that fails
        class FailWorker(BaseWorker):
            async def on_initialize(self):
                pass

            def get_base_streams(self):
                return ["test:stream"]

            async def process_message(self, stream, message_id, data):
                # Simulate failed processing
                return False

        config = WorkerConfig(
            worker_type="test",
            worker_id="test-1",
            consumer_group="test-group"
        )

        worker = FailWorker(config)
        worker.redis = AsyncMock()
        worker.redis.xack = AsyncMock()
        worker.redis.xadd = AsyncMock()  # For DLQ

        # Process a message
        await worker._process_with_semaphore(
            "test:stream",
            "123-0",
            {b"test": b"data"}
        )

        # Should NOT ACK the message
        worker.redis.xack.assert_not_called()
        assert worker.messages_processed == 0
        assert worker.messages_failed == 1

        # Not dead-lettered yet: the message stays pending and is retried;
        # it only goes to the DLQ after MAX_DELIVERIES (see test_pending_recovery.py)
        worker.redis.xadd.assert_not_called()

    @pytest.mark.asyncio
    async def test_exception_in_processing_not_acked(self):
        """Test that messages that throw exceptions are NOT ACK'd"""

        # Create a test worker that throws exception
        class ExceptionWorker(BaseWorker):
            async def on_initialize(self):
                pass

            def get_base_streams(self):
                return ["test:stream"]

            async def process_message(self, stream, message_id, data):
                # Simulate exception
                raise ValueError("Processing failed!")

        config = WorkerConfig(
            worker_type="test",
            worker_id="test-1",
            consumer_group="test-group"
        )

        worker = ExceptionWorker(config)
        worker.redis = AsyncMock()
        worker.redis.xack = AsyncMock()
        worker.redis.xadd = AsyncMock()  # For DLQ

        # Process a message
        await worker._process_with_semaphore(
            "test:stream",
            "123-0",
            {b"test": b"data"}
        )

        # Should NOT ACK the message
        worker.redis.xack.assert_not_called()
        assert worker.messages_processed == 0
        assert worker.messages_failed == 1

        # Not dead-lettered yet - retried via the pending entries list first
        worker.redis.xadd.assert_not_called()


class TestTaskExecutionWorkerACK:
    """Test TaskExecutionWorker ACK behavior"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["lookup", "park", "start", "missing_reply"])
    async def test_an_unknown_start_decision_leaves_the_delivery_pending(self, step):
        with patch.object(TaskExecutionWorker, "_init_handlers"):
            worker = TaskExecutionWorker(WorkerConfig("task_execution", "exec-1", "execution-group"))
        worker.redis = AsyncMock()
        worker.redis.hget.return_value = b"running"
        worker.redis.hgetall.return_value = {}
        error = ConnectionError("lost reply")
        if step == "lookup":
            worker.redis.hgetall.side_effect = error
        elif step == "park":
            worker.redis.eval.side_effect = error
        else:
            worker.redis.eval.side_effect = [0, error if step == "start" else None]
        worker.log_worker_debug = AsyncMock()
        worker.handle_task_failure = AsyncMock()
        handler = MagicMock(handler_id="counter", execute=AsyncMock())
        worker.handlers["test/v1"] = handler
        task = {"id": "t", "name": "count", "protocol": "test/v1", "method": "test/count"}
        await worker._process_with_semaphore("task:ready", "1-0", {
            b"task_id": b"t", b"workflow_id": b"wf", b"task": json.dumps(task).encode()})
        worker.redis.hgetall.assert_awaited_once_with(default_sharding.get_task_key("t", "wf").encode())
        expected = {"lookup": [], "park": [pause._PARK], "start": [pause._PARK, _START],
                    "missing_reply": [pause._PARK, _START]}
        assert [c.args[0] for c in worker.redis.eval.await_args_list] == expected[step]
        assert worker.messages_failed == 1
        worker.redis.xack.assert_not_awaited()
        worker.handle_task_failure.assert_not_awaited()
        handler.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_handler_returns_true_for_ack(self):
        """Test that tasks with no handler are ACK'd (to avoid infinite retry)"""

        config = WorkerConfig(
            worker_type="task_execution",
            worker_id="exec-1",
            consumer_group="execution-group"
        )

        worker = TaskExecutionWorker(config)
        worker.redis = AsyncMock()
        worker.handlers = {}  # No handlers

        # Mock event store
        worker.event_store = AsyncMock()

        # Mock Redis operations
        worker.redis.hgetall = AsyncMock(return_value={})  # Empty task data
        worker.redis.hset = AsyncMock()
        worker.redis.xadd = AsyncMock()
        worker.redis.eval = AsyncMock(return_value=0)  # early pause check

        # Create a task with proper Task fields
        task_data = {
            "id": "task-1",
            "workflow_id": "wf-1",
            "name": "custom_task",
            "type": "custom",
            "protocol": "unsupported/v1",
            "method": "execute",
            "config": {}
        }

        # Process should return True (ACK to prevent infinite retry)
        result = await worker.process_message(
            "{shard:0}:task:ready",
            "123-0",
            {
                "task_id": "task-1",
                "workflow_id": "wf-1",
                "task": json.dumps(task_data)
            }
        )

        assert result is True  # Should ACK to prevent infinite retry

        # Should mark task as failed
        worker.redis.hset.assert_called()
        call_args = worker.redis.hset.call_args_list
        # Find the call that sets status to failed
        status_set = False
        for call in call_args:
            if "mapping" in call[1] and b"status" in call[1]["mapping"]:
                assert call[1]["mapping"][b"status"] == b"failed"
                status_set = True
        assert status_set, "Task should be marked as failed"

    @pytest.mark.asyncio
    async def test_handler_exception_is_recorded_and_acked(self):
        """A handler exception is recorded as a task failure (-> RetryWorker) and ACKed.

        Not ACKing as well would redeliver the message and run/retry the task twice.
        """

        config = WorkerConfig(
            worker_type="task_execution",
            worker_id="exec-1",
            consumer_group="execution-group"
        )

        worker = TaskExecutionWorker(config)
        worker.redis = AsyncMock()

        # Mock event store
        worker.event_store = AsyncMock()

        # Mock Redis operations
        worker.redis.hgetall = AsyncMock(return_value={})  # Empty task data
        worker.redis.hset = AsyncMock()
        worker.redis.xadd = AsyncMock()
        worker.redis.eval = AsyncMock(side_effect=lambda script, *args: 0 if script == pause._PARK else b"")

        # Create a failing handler
        failing_handler = AsyncMock()
        failing_handler.can_handle.return_value = True
        failing_handler.execute.side_effect = Exception("Handler failed!")

        worker.handlers = {"test/v1": failing_handler}

        # Create a task with proper Task fields
        task_data = {
            "id": "task-1",
            "workflow_id": "wf-1",
            "name": "test_task",
            "type": "test",
            "protocol": "test/v1",
            "method": "execute",
            "config": {}
        }

        result = await worker.process_message(
            "{shard:0}:task:ready",
            "123-0",
            {
                "task_id": "task-1",
                "workflow_id": "wf-1",
                "task": json.dumps(task_data)
            }
        )

        assert result is True
        failed_streams = [c[0][0] for c in worker.redis.xadd.call_args_list]
        assert b"{shard:" in failed_streams[-1] and b":task:failed" in failed_streams[-1], \
            "failure must be emitted to task:failed for the RetryWorker"


class TestDependencyWorkerACK:
    """Test DependencyWorker ACK behavior"""

    @pytest.mark.asyncio
    async def test_dependency_check_exception_returns_false(self):
        """Test that exceptions in dependency checking cause retry"""

        config = WorkerConfig(
            worker_type="dependency",
            worker_id="dep-1",
            consumer_group="dependency-group"
        )

        worker = DependencyWorker(config)
        worker.redis = AsyncMock()

        # Make workflow fetch fail
        worker.redis.hget.side_effect = Exception("Redis error!")

        # Process should return False (retry)
        result = await worker.process_message(
            "{shard:0}:workflow:submitted",
            "123-0",
            {
                "workflow_id": "wf-1",
                "workflow": json.dumps({"tasks": []})
            }
        )

        assert result is False  # Should NOT ACK, leave for retry


class TestDeadLetterQueue:
    """Format of dead letter records (written after MAX_DELIVERIES, see test_pending_recovery.py)"""

    @pytest.mark.asyncio
    async def test_dlq_record_format(self):
        class W(BaseWorker):
            async def on_initialize(self):
                pass

            def get_base_streams(self):
                return ["test:stream"]

            async def process_message(self, stream, message_id, data):
                return True

        worker = W(WorkerConfig(worker_type="test", worker_id="test-1", consumer_group="test-group"))
        worker.redis = AsyncMock()

        await worker._emit_to_dead_letter_queue(
            "{shard:0}:task:ready", "123-0",
            {"workflow_id": "wf-1", "task_id": "task-1", "data": "test"},
            "Gave up after 5 deliveries")

        stream, dlq_data = worker.redis.xadd.call_args[0]
        assert stream == b"dead_letter:tasks"
        assert dlq_data[b"workflow_id"] == b"wf-1"
        assert dlq_data[b"task_id"] == b"task-1"
        assert dlq_data[b"original_stream"] == b"{shard:0}:task:ready"
        assert dlq_data[b"message_id"] == b"123-0"
        assert dlq_data[b"error"] == b"Gave up after 5 deliveries"
        assert b"failed_at" in dlq_data
        assert dlq_data[b"worker_id"] == b"test-1"


class TestStatelessDesign:
    """Verify stateless design - no persistent failure tracking"""

    @pytest.mark.asyncio
    async def test_no_state_tracking_between_failures(self):
        """Test that failures don't accumulate state"""

        # Create a worker that fails
        class FailWorker(BaseWorker):
            async def on_initialize(self):
                pass

            def get_base_streams(self):
                return ["test:stream"]

            async def process_message(self, stream, message_id, data):
                return False

        config = WorkerConfig(
            worker_type="test",
            worker_id="test-1",
            consumer_group="test-group"
        )

        worker = FailWorker(config)
        worker.redis = AsyncMock()
        worker.redis.xadd = AsyncMock()

        # Process same message multiple times
        for i in range(3):
            await worker._process_with_semaphore(
                "test:stream",
                "123-0",
                {b"data": b"test"}
            )

        # Each failure should be independent - no state tracking
        assert worker.messages_failed == 3  # Simple counter, not state

        # Nothing is ACKed or dead-lettered per failure; Redis' delivery counter
        # (not worker state) decides when a message goes to the DLQ
        worker.redis.xack.assert_not_called()
        worker.redis.xadd.assert_not_called()

        # No persistent state tracking (no failure counts, etc)
        assert not hasattr(worker, '_failure_counts')
        assert not hasattr(worker, '_failed_messages')


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

class TestRedeliveredCompletion:
    """A worker that died between storing a task's result and sending
    task:completed left a completed task nobody heard about: its dependents
    never started and the run failed as a zombie. The redelivered message now
    sends the completion again (the DependencyWorker counts it once) and does
    not run the task again."""

    @pytest.mark.asyncio
    async def test_a_redelivered_completed_task_sends_its_completion_again(self):
        worker = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="exec-1",
                                                  consumer_group="execution-group"))
        worker.redis = AsyncMock()
        worker.handlers = {}
        worker.event_store = AsyncMock()
        worker.redis.hgetall = AsyncMock(return_value={b"status": b"completed", b"result": b'{"answer": 42}'})
        worker.redis.xadd = AsyncMock()
        worker.redis.hset = AsyncMock()
        with patch("gleitzeit.workers.task_execution_worker.is_workflow_finished", AsyncMock(return_value=False)):
            acked = await worker.process_message("task:ready", "1-0", {"workflow_id": "wf-1", "task_id": "t-1",
                                                                      "task": json.dumps({"id": "t-1"})})
        assert acked is True
        sent = [c for c in worker.redis.xadd.call_args_list if b"task:completed" in c.args[0]]
        assert len(sent) == 1
        message = sent[0].args[1]
        assert message[b"task_id"] == b"t-1" and message[b"workflow_id"] == b"wf-1"
        assert message[b"result"] == b'{"answer": 42}' and message[b"redelivered"] == b"1"
        written = [str(c.args[0]) for c in worker.redis.hset.call_args_list]
        assert not [k for k in written if "t-1" in k and ":log:" not in k]   # not run again, its record untouched

    @pytest.mark.asyncio
    async def test_a_completion_is_written_once_with_its_announcement(self):
        """Against Redis: status, result and task:completed together; a second
        completion (the task ran twice) leaves the first result - the one its
        dependents used - and is not announced again."""
        import uuid
        import redis.asyncio as aioredis
        from conftest import TEST_DB
        from gleitzeit.core.models import TaskResult, TaskStatus
        from gleitzeit.core.sharding import default_sharding as sh

        wf, task = f"wf-once-{uuid.uuid4().hex[:8]}", "t-1"
        worker = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="exec-1",
                                                  consumer_group="execution-group"))
        # its own database: in the server's, the running DependencyWorker took the
        # completion and made a state for this run that never existed (debris
        # found in the server's Redis)
        worker.redis = aioredis.from_url(f"redis://localhost:6379/{TEST_DB}")
        worker.handlers = {}
        worker.event_store = AsyncMock()
        state, stream = sh.get_task_key(task, wf).encode(), sh.get_stream_key("task:completed", wf).encode()
        try:
            with patch("gleitzeit.workers.task_execution_worker.finish_attempt", AsyncMock()):
                for value in ({"v": 1}, {"v": 2}):
                    await worker.emit_task_completed(task, wf, TaskResult(task_id=task, workflow_id=wf,
                                                                          status=TaskStatus.COMPLETED, result=value))
            stored = await worker.redis.hgetall(state)
            # the stream is the shard's (every run of it): only this run's entries
            entries = [e for e in await worker.redis.xrange(stream) if e[1][b"workflow_id"] == wf.encode()]
            assert stored[b"status"] == b"completed" and json.loads(stored[b"result"]) == {"v": 1}
            assert len(entries) == 1 and entries[0][1][b"task_id"] == b"t-1"
            assert json.loads(entries[0][1][b"result"]) == {"v": 1}
        finally:                    # never the stream itself - it is shared, with the workers' groups
            mine = [e[0] for e in await worker.redis.xrange(stream) if e[1].get(b"workflow_id") == wf.encode()]
            if mine:
                await worker.redis.xdel(stream, *mine)
            await worker.redis.delete(state)
            await worker.redis.aclose()
