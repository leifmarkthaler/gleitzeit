"""
Retry worker for Gleitzeit.

Handles retry decisions and scheduling in a centralized, stateless manner.
All retry logic is consolidated here instead of being spread across workers.
"""

import json
import time
import logging
from typing import Dict, Any, Optional, List
from datetime import datetime

from .base import BaseWorker
from ..core.models import TaskStatus
from ..core.event_store import EventType, EventLevel
from ..core.stateless_retry_service import (
    StatelessRetryService,
    RetryContext,
    RetryDecision
)
from ..core.sharding import default_sharding
from ..core import run_guard
from ..core.run_guard import RUN_CLOSED
from ..core.timers import due_index_key
from ..core.workflow_state import is_workflow_finished
from ..core import run_graph

logger = logging.getLogger(__name__)

# KEYS: the task's state hash, its timer metadata, the shard's due index, the
# run's pending-timer set, the run's handled failure messages. ARGV: task id,
# wake time, n, the failure message (task:stream id - "" if unknown), n task
# field/value pairs, then the timer's field/value pairs. 1: scheduled; 0: the
# task completed meanwhile; -1: a retry is scheduled already, or this failure
# message scheduled one before (redelivered after its retry started: it counted
# one attempt more - audit 0.5.6, E8). ARGV[5]: the attempt that failed ("" if
# the message does not say): the message counts once per attempt (the
# reconciliation's lost report and the worker's own failure of one attempt used
# two retries - adversarial audit E01), and -2 for an attempt that is not the
# task's current one or a task pending again after retry_workflow (a second run
# was scheduled next to the resume's - E02).
# A task failed for good - unless it completed or was cancelled meanwhile (it
# ran twice: a redelivery, a lost-task retry, and the other run finished). The
# status check, the mark, tasks:failed and task:permanently_failed in one step:
# marked unconditionally, a late failure turned a completed task into failed
# once its run had finished (audit 0.5.6, E3).
# KEYS: the task's state, tasks:failed, task:permanently_failed. ARGV: task id,
# n, n field/value pairs for the task, then the stream message's pairs.
# Returns the status that stopped it, or "" when marked.
_FAIL_FOR_GOOD = RUN_CLOSED + """
local closed = run_closed(KEYS[4])                -- the run's state: gone or archived, nothing written
if closed then return closed end
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'completed' or status == 'cancelled' then return status end
local n = tonumber(ARGV[2])
redis.call('HSET', KEYS[1], unpack(ARGV, 3, 2 + 2 * n))
redis.call('SADD', KEYS[2], ARGV[1])
redis.call('XADD', KEYS[3], '*', unpack(ARGV, 3 + 2 * n))
return ''
"""

_SCHEDULE_RETRY = RUN_CLOSED + """
if run_closed(KEYS[6]) then return -3 end         -- the run's state: gone or archived, nothing written
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'completed' then return 0 end
if status == 'scheduled' and redis.call('HGET', KEYS[1], 'timer_type') == 'retry'
   and redis.call('EXISTS', KEYS[2]) == 1 then return -1 end
if ARGV[5] ~= '' then
  if redis.call('HGET', KEYS[1], 'execution_id') ~= ARGV[5] then return -2 end
  if status == 'pending' or status == 'queued' then return -2 end
end
if ARGV[4] ~= '' and redis.call('SADD', KEYS[5], ARGV[4]) == 0 then return -1 end
local n = tonumber(ARGV[3])
redis.call('HSET', KEYS[1], unpack(ARGV, 6, 5 + 2 * n))
redis.call('HSET', KEYS[2], unpack(ARGV, 6 + 2 * n))
redis.call('ZADD', KEYS[3], tonumber(ARGV[2]), KEYS[2])
redis.call('SADD', KEYS[4], ARGV[1])
return 1
"""


RETRY_SEEN = "retry_seen"      # the failure messages that scheduled a retry (task id:stream id)


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class RetryWorker(BaseWorker):
    """
    Specialized worker for handling retry logic.

    This worker:
    - Processes task failures
    - Makes retry decisions using stateless service
    - Schedules retries via timer mechanism
    - Records retry metrics
    - Manages retry budgets
    """

    def __init__(self, config):
        """
        Initialize retry worker.

        Args:
            config: WorkerConfig instance
        """
        super().__init__(config)

        # Initialize stateless retry service
        retry_config = {}  # Will get from config if needed
        self.retry_service = None  # Will be initialized in initialize()

        # Worker-specific configuration
        self.batch_size = config.batch_size or 10
        self.process_timeout = 30  # Default timeout

        logger.info(
            f"RetryWorker {config.worker_id} initialized with "
            f"batch_size={self.batch_size}"
        )

    async def initialize(self):
        """Initialize worker resources."""
        await super().initialize()

        # Initialize retry service with Redis connection
        self.retry_service = StatelessRetryService(
            redis_client=self.redis,
            config={}  # Use default retry config
        )

        logger.info(f"RetryWorker {self.config.worker_id} initialized retry service")

    async def on_initialize(self):
        """Custom initialization for RetryWorker."""
        # Initialize event store if needed
        from ..core.event_store import EventStore
        self.event_store = EventStore(self.redis, {})  # Use default config
        logger.info(f"RetryWorker {self.config.worker_id} event store initialized")

    def get_base_streams(self) -> List[str]:
        """
        Get base stream patterns this worker processes.

        Returns:
            List of stream patterns (will be sharded)
        """
        return ["task:failed"]

    async def process_message(
        self,
        stream: str,
        msg_id: str,
        data: Dict
    ) -> bool:
        """
        Process a retry-related message.

        Args:
            stream: Stream the message came from
            msg_id: Message ID
            data: Message data

        Returns:
            True to ACK message, False to retry later
        """
        try:
            if "task:failed" in stream:
                return await self._handle_task_failure(data, message_id=msg_id)

            else:
                logger.warning(f"Unknown stream type: {stream}")
                return True  # ACK unknown messages

        except Exception as e:
            logger.error(f"Error processing retry message: {e}", exc_info=True)
            # Log to Redis for queryability
            await self.log_worker_error(
                "process_message",
                e,
                stream=stream,
                message_id=msg_id
            )
            return False  # Don't ACK, retry later

    async def _handle_task_failure(self, data: Dict[str, str], message_id: Optional[str] = None) -> bool:
        """
        Handle a task failure and determine if retry is needed.

        Args:
            data: Failure data including task_id, workflow_id, error

        Returns:
            True if handled successfully
        """
        task_id = data.get('task_id')
        workflow_id = data.get('workflow_id')
        error_msg = data.get('error', 'Unknown error')
        error_type = data.get('error_type', 'Exception')

        if not task_id or not workflow_id:
            logger.error("Missing task_id or workflow_id in failure message")
            # Log validation error to Redis
            await self.log_worker_error(
                "_handle_task_failure",
                ValueError("Missing task_id or workflow_id in failure message"),
                data=str(data)
            )
            return True  # ACK invalid message

        try:
            # No retries for a workflow that has already finished (e.g. another task
            # failed meanwhile) - but the failure is still recorded: otherwise the
            # task stays "running" forever and a resume of the workflow misses it.
            if await is_workflow_finished(self.redis, workflow_id):
                logger.info(f"Not retrying {task_id}: workflow {workflow_id} already finished")
                await self._mark_permanently_failed(
                    task_id, workflow_id, error_msg, RetryDecision.SKIP,
                    {"reason": "workflow already finished"})
                return True

            # Get task data from Redis
            task_key = default_sharding.get_task_key(task_id, workflow_id).encode()
            task_data = await self.redis.hgetall(task_key)

            # It completed meanwhile (it ran twice - a redelivery, a lost-task
            # retry - and the other run finished): its completion stands; a
            # retry used to set it back to pending and run it again.
            if task_data.get(b"status") == b"completed":
                logger.info(f"Not retrying {task_id}: it completed meanwhile")
                return True
            # a failure of an attempt that is not the task's current one (started
            # again, or pending again after retry_workflow): over - neither a retry
            # nor a permanent failure (adversarial audit E02)
            failed_attempt = data.get('execution_id') or ""
            if failed_attempt and (task_data.get(b"execution_id", b"").decode() != failed_attempt
                                   or task_data.get(b"status") in (b"pending", b"queued")):
                logger.info(f"Not retrying {task_id}: the failure is of an earlier attempt ({failed_attempt})")
                return True

            # The task's own `retry:` settings from the workflow definition
            task_def = await run_graph.task(self.redis, workflow_id, task_id)
            task_retry = (task_def or {}).get('retry') or None

            # Get current retry count
            current_attempt = int(task_data.get(b"retry_count", b"0"))

            # Extract service/handler info
            method = task_data.get(b"method", b"").decode()
            service_name = method.split('/')[0] if '/' in method else None

            # Create retry context
            context = RetryContext(
                task_id=task_id,
                workflow_id=workflow_id,
                error_type=error_type,
                error_msg=error_msg,
                current_attempt=current_attempt,
                service_name=service_name,
                handler_type=service_name
            )

            # Make retry decision
            decision, metadata = await self.retry_service.should_retry(context, task_retry)

            logger.info(
                f"Retry decision for {task_id}: {decision.value} "
                f"(attempt {current_attempt})"
            )

            if decision == RetryDecision.RETRY:
                # Schedule retry
                await self._schedule_retry(
                    task_id,
                    workflow_id,
                    metadata['delay'],
                    current_attempt + 1,
                    error_msg,
                    task_payload=data.get('task'),
                    message_id=message_id,
                    execution_id=data.get('execution_id') or None
                )

            else:
                # Mark as permanently failed
                await self._mark_permanently_failed(
                    task_id,
                    workflow_id,
                    error_msg,
                    decision,
                    metadata
                )

            return True

        except Exception as e:
            logger.error(f"Error handling task failure: {e}", exc_info=True)
            # Log to Redis for queryability
            await self.log_worker_error(
                "_handle_task_failure",
                e,
                workflow_id=workflow_id if 'workflow_id' in locals() else None,
                task_id=task_id if 'task_id' in locals() else None,
                error_msg=error_msg if 'error_msg' in locals() else None
            )
            return False

    async def _schedule_retry(
        self,
        task_id: str,
        workflow_id: str,
        delay: float,
        next_attempt: int,
        error_msg: str,
        task_payload: Optional[str] = None,
        message_id: Optional[str] = None,
        execution_id: Optional[str] = None
    ) -> None:
        """Schedule a task retry via a retry timer.

        `task_payload` is the exact task message that failed (parameters already
        resolved, inputs included); the timer re-queues it unchanged.
        """
        wake_time = time.time() + delay
        shard = default_sharding.get_shard(workflow_id)

        task_key = default_sharding.get_task_key(task_id, workflow_id).encode()

        task_fields = {
            b"status": TaskStatus.SCHEDULED.encode(),
            b"retry_count": str(next_attempt).encode(),
            b"last_error": error_msg.encode(),
            b"wake_time": str(wake_time).encode(),
            b"timer_type": b"retry",
            b"last_attempt_at": datetime.utcnow().isoformat().encode()
        }
        timer = {
            b"workflow_id": workflow_id.encode(),
            b"task_id": task_id.encode(),
            b"shard": str(shard).encode(),
            b"wake_time": str(wake_time).encode(),
            b"timer_type": b"retry",
            b"created_at": datetime.utcnow().isoformat().encode(),
            b"retry_attempt": str(next_attempt).encode(),
            b"last_error": error_msg.encode(),
            **({b"task_payload": task_payload.encode()} if task_payload else {})}
        # The task's status and its retry timer in one Lua script (core/timers.py
        # keeps a timer as metadata + due-index entry + pending set, one hash
        # slot with the task): not for a task that completed meanwhile, and not
        # twice - a redelivered failure message used to count one more attempt.
        scheduled = await self.redis.eval(
            _SCHEDULE_RETRY, 6, task_key,
            default_sharding.get_timer_key("metadata", workflow_id, task_id).encode(),
            due_index_key(shard).encode(),
            default_sharding.get_timer_key("pending", workflow_id).encode(),
            default_sharding.get_workflow_key(RETRY_SEEN, workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            task_id.encode(), str(wake_time).encode(), len(task_fields),
            (f"{task_id}:attempt:{execution_id}" if execution_id
             else f"{task_id}:{_text(message_id)}" if message_id else "").encode(),
            (execution_id or "").encode(),
            *[x for kv in task_fields.items() for x in kv], *[x for kv in timer.items() for x in kv])
        if scheduled == -3:
            await run_guard.refused(self.redis, "retry", workflow_id, "gone or archived")
            return
        if scheduled != 1:
            logger.info(f"Retry of {task_id} not scheduled: " + {
                0: "it completed meanwhile", -1: "already scheduled for this failure",
                -2: "the failure is of an earlier attempt (the task was retried or resumed)"}.get(scheduled, "?"))
            return

        # Emit retry scheduled event
        if hasattr(self, 'event_store'):
            await self.event_store.store_event(
                event_type=EventType.TASK_RETRY_SCHEDULED,
                workflow_id=workflow_id,
                task_id=task_id,
                level=EventLevel.IMPORTANT,
                data={
                    'attempt': next_attempt,
                    'delay': delay,
                    'wake_time': wake_time,
                    'error': error_msg
                }
            )

        logger.info(
            f"Scheduled retry for {task_id} in {delay:.2f}s "
            f"(attempt {next_attempt})"
        )

    async def _mark_permanently_failed(
        self,
        task_id: str,
        workflow_id: str,
        error_msg: str,
        decision: RetryDecision,
        metadata: Dict[str, Any]
    ) -> None:
        """Mark task as permanently failed - and tell the DependencyWorker (it
        fails the workflow and blocks the remaining tasks; retryable failures
        never reach it). Not a task that completed or was cancelled meanwhile."""
        now = datetime.utcnow().isoformat().encode()
        fields = {b"status": TaskStatus.FAILED.encode(), b"error": error_msg.encode(),
                  b"retry_decision": decision.value.encode(), b"retry_metadata": json.dumps(metadata).encode(),
                  b"failed_at": now}
        message = {b"workflow_id": workflow_id.encode(), b"task_id": task_id.encode(), b"status": b"failed",
                   b"error": error_msg.encode(), b"timestamp": now}
        stopped = await self.redis.eval(
            _FAIL_FOR_GOOD, 4,
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            default_sharding.get_workflow_key("tasks:failed", workflow_id).encode(),
            default_sharding.get_stream_key("task:permanently_failed", workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            task_id.encode(), len(fields), *[x for kv in fields.items() for x in kv],
            *[x for kv in message.items() for x in kv])
        if stopped:
            stopped = stopped.decode() if isinstance(stopped, bytes) else stopped
            if stopped in ("gone", "archived"):
                await run_guard.refused(self.redis, "failure", workflow_id, stopped)
                return
            logger.info(f"Not marking {task_id} failed: it is {stopped} - that outcome stands")
            return

        # Record failure in metrics
        await self.retry_service.record_retry_failure(workflow_id, task_id)

        # Emit permanent failure event
        if hasattr(self, 'event_store'):
            await self.event_store.store_event(
                event_type=EventType.TASK_FAILED,
                workflow_id=workflow_id,
                task_id=task_id,
                level=EventLevel.CRITICAL,
                data={
                    'error': error_msg,
                    'retry_decision': decision.value,
                    'metadata': metadata
                }
            )

        logger.warning(
            f"Task {task_id} permanently failed: {decision.value} "
            f"({metadata})"
        )

    async def get_retry_metrics(self, workflow_id: str) -> Dict[str, Any]:
        """
        Get retry metrics for a workflow.

        Args:
            workflow_id: Workflow identifier

        Returns:
            Retry metrics dictionary
        """
        return await self.retry_service.get_retry_metrics(workflow_id)

    async def stop(self):
        """Clean up worker resources."""
        logger.info(f"Stopping RetryWorker {self.config.worker_id}")
        await super().stop()