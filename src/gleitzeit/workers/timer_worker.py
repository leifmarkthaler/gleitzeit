"""
Timer worker Gleitzeit

Timer worker: fires due timers (task sleeps, retry delays) from the per-shard
due index; timer metadata stays the source of truth (see core/timers.py).
"""

import asyncio
import json
import logging
import os
from typing import Dict, Any, List, Optional
from datetime import datetime
import time

from .base import BaseWorker, WorkerConfig
from ..core.sharding import default_sharding
from ..core import run_guard
from ..core.run_guard import RUN_CLOSED
from ..core.timers import due_index_key, index_existing_timers
from ..core.workflow_state import is_workflow_finished
from ..core.statuses import TASK_FINAL
from ..core import run_graph
from ..core.events import EventType
from ..core.event_store import EventStore, EventLevel

logger = logging.getLogger(__name__)

# KEYS: the task's state hash, the run's task:ready stream. ARGV: the message's
# field/value pairs. 1: pending and queued; 0: the task completed meanwhile.
# KEYS: task, task:ready, the run's state (absent or archived: nothing, -1)
_REQUEUE_RETRY = RUN_CLOSED + """
if run_closed(KEYS[3]) then return -1 end
if redis.call('HGET', KEYS[1], 'status') == 'completed' then return 0 end
redis.call('HSET', KEYS[1], 'status', 'pending')
redis.call('XADD', KEYS[2], '*', unpack(ARGV))
return 1
"""


class TimerWorker(BaseWorker):
    """
    Worker that fires due timers (task sleeps and retry delays).

    - Every second, asks each shard's due index (sorted set by wake time, see
      core/timers.py) for timers whose wake time has passed - cost depends on
      the number of due timers, not on the size of Redis
    - Atomic check-and-delete in Lua, so each timer fires once with several workers
    - Full audit trail for every timer
    """

    MAX_FIRE_ATTEMPTS = 5  # a timer whose firing keeps failing is dropped after this

    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        self.timers_fired = 0
        self.scan_interval = 1.0  # fire due timers every second
        # Safety net: re-index timer metadata missing from the due index (see
        # core/timers.py) - a lost index entry delays a timer, never loses it
        self.reindex_interval = 300.0
        self._last_reindex = 0.0
        self.lua_script = None
        self.lua_script_sha = None

    async def on_initialize(self):
        """Initialize timer worker resources"""
        # Initialize event store for publishing timer events
        self.event_store = EventStore(self.redis, config={
            'max_events_per_workflow': 10000,
            'event_ttl_seconds': 86400 * 30  # 30 days
        })

        # Load and register Lua script for atomic timer deletion
        await self._load_lua_script()

        # Timers created before the due index existed (or orphaned): index them
        await self._reindex()

        logger.info(f"TimerWorker initialized (due index, {self.scan_interval}s interval)")

    async def _load_lua_script(self):
        """Load Lua script for atomic timer check-and-delete"""
        script_path = os.path.join(
            os.path.dirname(__file__),
            'lua',
            'get_and_delete_timer_if_expired.lua'
        )

        try:
            with open(script_path, 'r') as f:
                self.lua_script = f.read()

            # Register script with Redis
            self.lua_script_sha = await self.redis.script_load(self.lua_script.encode())
            # script_load may return bytes or str depending on Redis client
            sha_str = self.lua_script_sha.decode() if isinstance(self.lua_script_sha, bytes) else self.lua_script_sha
            logger.info(f"Loaded Lua script: {sha_str}")

        except FileNotFoundError:
            logger.error(f"Lua script not found at {script_path}")
            raise
        except Exception as e:
            logger.error(f"Failed to load Lua script: {e}")
            raise

    def get_base_streams(self) -> List[str]:
        """Return streams this worker consumes from"""
        # Timer worker doesn't consume streams - it scans metadata directly
        return []

    async def process_message(
        self,
        stream: str,
        message_id: str,
        data: Dict
    ) -> bool:
        """Timer worker doesn't process stream messages"""
        # This method is required by BaseWorker but not used by TimerWorker
        # since we scan metadata directly instead of consuming streams
        return True

    async def run(self):
        """Main worker loop - scan for expired timers every second"""
        logger.info(f"Worker {self.config.worker_id} starting timer scan loop")

        self._running = True

        # Start heartbeat task (includes worker registration)
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        # Start timer scanning task
        scan_task = asyncio.create_task(self._timer_scan_loop())

        try:
            await scan_task                     # until the worker stops
        except asyncio.CancelledError:
            logger.info(f"Worker {self.config.worker_id} cancelled")
        finally:
            self._running = False
            scan_task.cancel()
            heartbeat_task.cancel()             # the heartbeat runs until it is cancelled (base.py)
            await self._cleanup()

    async def _timer_scan_loop(self):
        """Continuously scan for expired timers"""
        logger.info("Timer scan loop started")

        while self._running:
            try:
                current_time = time.time()
                if current_time - self._last_reindex >= self.reindex_interval:
                    await self._reindex()
                await self._scan_all_shards_for_expired_timers(current_time)
                await asyncio.sleep(self.scan_interval)

            except Exception as e:
                logger.error(f"Error in timer scan loop: {e}", exc_info=True)
                await self.log_worker_error("timer_scan_loop", e)
                await asyncio.sleep(self.scan_interval)

        logger.info("Timer scan loop ended")

    async def _reindex(self):
        """Index timer metadata that has no due-index entry (startup + every 5 min)."""
        self._last_reindex = time.time()
        added = await index_existing_timers(self.redis)
        if added:
            logger.warning(f"Re-indexed {added} timer(s) that were missing from the due index")

    async def _scan_all_shards_for_expired_timers(self, current_time: float):
        """Scan all shards for expired timers"""
        fired_count = 0

        for shard in range(default_sharding.num_shards):
            shard_fired = await self._scan_shard_for_expired_timers(shard, current_time)
            fired_count += shard_fired

        if fired_count > 0:
            self.timers_fired += fired_count
            logger.info(f"Fired {fired_count} timers (total: {self.timers_fired})")

    async def _scan_shard_for_expired_timers(self, shard: int, current_time: float) -> int:
        """Fire the due timers of one shard (from its due index)"""
        index = due_index_key(shard).encode()
        fired_count = 0
        try:
            while True:
                keys = await self.redis.zrangebyscore(index, "-inf", current_time, start=0, num=100)
                if not keys:
                    break
                for key in keys:
                    if await self._try_fire_timer(key, current_time, index):
                        fired_count += 1
                if len(keys) < 100:
                    break
        except Exception as e:
            logger.error(f"Error scanning shard {shard}: {e}", exc_info=True)
        return fired_count

    async def _try_fire_timer(self, key: bytes, current_time: float, index: bytes) -> Optional[Dict]:
        """
        Atomically check if timer is expired and delete it.
        Returns metadata if timer was fired, None otherwise.
        """
        try:
            # Use Lua script for atomic check-and-delete
            result = await self.redis.evalsha(
                self.lua_script_sha,
                2,
                key,
                index,
                str(current_time).encode()
            )

            if not result:
                # Timer not expired or already deleted by another worker
                return None

            # Parse metadata from Lua result (list of alternating keys/values)
            metadata = {}
            for i in range(0, len(result), 2):
                k = result[i].decode() if isinstance(result[i], bytes) else result[i]
                v = result[i+1].decode() if isinstance(result[i+1], bytes) else result[i+1]
                metadata[k] = v

            # Fire the timer. The Lua script already deleted the metadata (that is
            # how only one worker gets to fire it), so on failure put it back -
            # otherwise the timer, and the sleep/retry task waiting on it, is lost.
            try:
                await self._fire_timer(metadata)
            except Exception as e:
                attempts = int(metadata.get('fire_attempts', 0)) + 1
                if attempts < self.MAX_FIRE_ATTEMPTS:
                    metadata['fire_attempts'] = str(attempts)
                    wf = metadata.get('workflow_id') or ''
                    if wf:          # back only for a run that exists (core/run_guard.py)
                        await run_guard.write(self.redis, wf, [
                            run_guard.hset(key, {k.encode(): str(v).encode() for k, v in metadata.items()}),
                            ("ZADD", index, repr(float(metadata.get('wake_time', current_time))), key)])
                    logger.warning(f"Firing timer {key.decode()} failed (attempt {attempts}), will retry: {e}")
                else:
                    logger.error(f"Giving up on timer {key.decode()} after {attempts} attempts: {e}")
                await self.log_worker_error("fire_timer", e, timer_key=key.decode(), attempt=attempts)
                return None

            return metadata

        except Exception as e:
            logger.error(f"Error firing timer {key}: {e}", exc_info=True)
            await self.log_worker_error("try_fire_timer", e, timer_key=key.decode())
            return None

    async def _fire_timer(self, metadata: Dict[str, str]):
        """Fire an expired timer"""
        workflow_id = metadata.get('workflow_id')
        task_id = metadata.get('task_id')
        timer_type = metadata.get('timer_type', 'sleep')
        wake_time = float(metadata.get('wake_time', 0))

        if not workflow_id or not task_id:
            logger.warning(f"Invalid timer metadata: missing workflow_id or task_id")
            return

        logger.info(
            f"Firing {timer_type} timer for task {task_id} "
            f"(wake_time={datetime.fromtimestamp(wake_time).isoformat()})"
        )

        # Emit TIMER_FIRED event for audit
        await self.event_store.store_event(
            event_type=EventType.TIMER_FIRED,
            workflow_id=workflow_id,
            task_id=task_id,
            level=EventLevel.IMPORTANT,
            data={
                'timer_type': timer_type,
                'wake_time': wake_time,
                'fired_at': time.time(),
                'scheduled_at': metadata.get('created_at')
            }
        )

        # Process based on timer type
        if timer_type == "retry":
            await self._handle_retry_timer(workflow_id, task_id, metadata)
        else:
            await self._complete_timer_task(workflow_id, task_id, metadata)

        # Remove from pending set
        pending_key = default_sharding.get_timer_key("pending", workflow_id)
        await self.redis.srem(pending_key.encode(), task_id.encode())

    async def _complete_timer_task(
        self,
        workflow_id: str,
        task_id: str,
        metadata: Dict[str, str]
    ):
        """
        Mark timer task as completed and emit completion event.
        """
        logger.info(f"Completing timer task {task_id} for workflow {workflow_id}")

        # Validate task state before completion
        task_key = default_sharding.get_task_key(task_id, workflow_id)
        task_state = await self.redis.hgetall(task_key.encode())

        if not task_state:
            logger.warning(f"Task {task_id} no longer exists, skipping timer completion")
            return

        current_status = task_state.get(b"status", b"").decode()
        # skipped/blocked tasks were missing: a timer could "complete" a blocked task
        if current_status in TASK_FINAL:
            logger.info(f"Task {task_id} is {current_status}, skipping timer completion")
            return

        # Build result data
        timer_type = metadata.get('timer_type', 'sleep')
        result_data = {
            "timer_fired": True,
            "timer_type": timer_type,
            "fired_at": datetime.utcnow().isoformat()
        }

        # Mark timer task as completed and tell the DependencyWorker - one guarded
        # write: nothing for a run that is gone or archived (criterion R5)
        completion_time = datetime.utcnow().isoformat()
        why = await run_guard.write(self.redis, workflow_id, [
            run_guard.hset(task_key, {
                b"status": b"completed",
                b"completed_at": completion_time.encode(),
                b"timer_fired_at": completion_time.encode(),
                b"result": json.dumps(result_data).encode()}),
            ("XADD", default_sharding.get_stream_key("task:completed", workflow_id), "*",
             b"workflow_id", workflow_id, b"task_id", task_id, b"result", json.dumps(result_data),
             b"timestamp", datetime.utcnow().isoformat())], kind="timer_completion")
        if why:
            return

        logger.info(f"Timer task {task_id} marked as completed and event emitted")

    async def _handle_retry_timer(
        self,
        workflow_id: str,
        task_id: str,
        metadata: Dict[str, str]
    ):
        """
        Handle expired retry timer - re-queue task to ready stream.
        """
        logger.info(f"Retry timer expired for task {task_id} in workflow {workflow_id}")

        if await is_workflow_finished(self.redis, workflow_id):
            logger.info(f"Dropping retry of {task_id}: workflow {workflow_id} already finished")
            return

        # Re-run exactly the task message that failed (parameters resolved, inputs
        # included). Fall back to the raw definition for timers scheduled before
        # task_payload was stored.
        payload = metadata.get('task_payload')
        if payload:
            task_json = payload
        else:
            task_data = await run_graph.task(self.redis, workflow_id, task_id)
            if not task_data:
                logger.error(f"Task {task_id} not found in workflow {workflow_id}")
                return
            task_json = json.dumps(task_data)

        # Back to pending and into the ready queue in one Lua script: the timer is
        # gone once fired (get-and-delete) - a crash between the two writes left
        # the task pending with no message. Not for a task that completed
        # meanwhile (it ran twice and the other run finished).
        requeued = await self.redis.eval(
            _REQUEUE_RETRY, 3,
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            default_sharding.get_stream_key("task:ready", workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            b"workflow_id", workflow_id.encode(), b"task_id", task_id.encode(),
            b"task", task_json.encode(), b"timestamp", datetime.utcnow().isoformat().encode())
        if requeued == -1:
            await run_guard.refused(self.redis, "timer_retry", workflow_id, "gone or archived")
            return
        if not requeued:
            logger.info(f"Dropping retry of {task_id}: it completed meanwhile")
            return

        logger.info(f"Task {task_id} re-queued to task:ready stream for retry")
