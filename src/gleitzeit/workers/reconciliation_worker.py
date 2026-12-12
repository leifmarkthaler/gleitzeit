"""
Workflow State Reconciliation Worker

Periodically scans workflows and ensures state consistency.
Fixes workflows stuck in incorrect states due to worker crashes.
"""

import asyncio
import logging
import json
import uuid
from typing import Dict, List, Optional
from datetime import datetime
from contextlib import asynccontextmanager

from .base import BaseWorker, WorkerConfig
from ..core.models import WorkflowStatus
from ..core.resolution import resolve_task_parameters
from ..core import run_graph, run_progress
from ..core.archive import mark_finished
from ..core.task_record import finish_attempt
from ..core.sharding import default_sharding
from ..core import run_guard
from ..core.reconciliation_sharding import ReconciliationShardAssignment

logger = logging.getLogger(__name__)


class LockAcquisitionError(Exception):
    """Raised when unable to acquire distributed lock"""
    pass


class ReconciliationLock:
    """Context manager for distributed shard lock"""

    def __init__(self, redis, lock_key: str, lock_value: str, ttl: int):
        self.redis = redis
        self.lock_key = lock_key
        self.lock_value = lock_value
        self.ttl = ttl
        self._released = False

    async def release(self):
        """Release the lock if we still own it"""
        if self._released:
            return

        # Use Lua script to ensure we only delete our own lock
        lua_script = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("del", KEYS[1])
        else
            return 0
        end
        """

        try:
            await self.redis.eval(
                lua_script.encode(),
                1,
                self.lock_key.encode(),
                self.lock_value.encode()
            )
            self._released = True
            logger.debug(f"Released lock {self.lock_key}")
        except Exception as e:
            logger.warning(f"Failed to release lock {self.lock_key}: {e}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.release()


class WorkflowReconciliationWorker(BaseWorker):
    """
    Periodically scans workflows and fixes inconsistent states.

    Unlike other workers that consume Redis Streams, this worker:
    - Runs on a timer-based loop (configurable interval)
    - Scans all shards for running workflows
    - Uses distributed locks to coordinate with other instances
    - Fixes inconsistencies found in workflow states

    Reconciliation Checks:
    1. Task count consistency - Recalculates if counts don't match reality
    2. Hard fail policy - Marks workflows as failed if any task failed
    3. Completion detection - Marks workflows as completed when all tasks done
    4. Zombie detection - Identifies workflows stuck with no activity
    """

    # Configuration defaults
    SCAN_INTERVAL = 60  # seconds between scans
    BATCH_SIZE = 100  # workflows per batch
    LOCK_TTL = 120  # seconds for distributed lock
    ZOMBIE_THRESHOLD = 600  # 10 minutes of inactivity
    MAX_CONCURRENT = 5  # max workflows to reconcile concurrently

    def __init__(self, config: WorkerConfig):
        super().__init__(config)

        # Load configuration from config.extra or use defaults
        self.scan_interval = config.extra.get('scan_interval', self.SCAN_INTERVAL)
        self.batch_size = config.extra.get('batch_size', self.BATCH_SIZE)
        self.lock_ttl = config.extra.get('lock_ttl', self.LOCK_TTL)
        self.zombie_threshold = config.extra.get('zombie_threshold', self.ZOMBIE_THRESHOLD)
        self.max_concurrent_reconciliations = config.extra.get('max_concurrent', self.MAX_CONCURRENT)

        # Bug #19: Removed in-memory metrics - worker is now stateless
        # Use structured logging via LoggingMixin for observability

        # Reconciliation semaphore
        self._reconciliation_semaphore = asyncio.Semaphore(self.max_concurrent_reconciliations)

        # Shard assignment manager (will be initialized in on_initialize)
        self.shard_assignment: Optional[ReconciliationShardAssignment] = None
        self._shard_heartbeat_task = None

    async def on_initialize(self):
        """Initialize worker resources"""
        # Initialize shard assignment manager
        self.shard_assignment = ReconciliationShardAssignment(
            redis=self.redis,
            total_shards=16,
            heartbeat_interval=30,
            member_id=self.config.worker_id,
        )

        # Get initial shard assignment
        self.assigned_shards = await self.shard_assignment.get_assigned_shards()

        logger.info(
            f"WorkflowReconciliationWorker initialized: "
            f"scan_interval={self.scan_interval}s, "
            f"batch_size={self.batch_size}, "
            f"shards={self.assigned_shards}"
        )

    def get_base_streams(self) -> List[str]:
        """
        This worker doesn't consume streams - it uses timer-based scanning.
        Return empty list to satisfy BaseWorker interface.
        """
        return []

    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        """
        This worker doesn't process messages from streams.
        Return True to satisfy BaseWorker interface.
        """
        return True

    async def run(self):
        """
        Main reconciliation loop - timer-based instead of stream-based.

        Overrides BaseWorker.run() to implement custom timer loop.
        """
        self._running = True

        # Setup graceful shutdown
        import signal
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._handle_shutdown)

        # Start heartbeat task
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        # Start shard assignment heartbeat task
        if self.shard_assignment:
            self._shard_heartbeat_task = asyncio.create_task(
                self.shard_assignment.start_heartbeat()
            )

        try:
            # Initial delay to let system stabilize (returns early on shutdown)
            await self.sleep_unless_stopped(5)

            while self._running:
                # Refresh shard assignment
                if self.shard_assignment:
                    self.assigned_shards = await self.shard_assignment.get_assigned_shards()

                try:
                    scan_start = datetime.utcnow()

                    # Reconcile all assigned shards
                    await self.reconcile_all_shards()

                    scan_duration = (datetime.utcnow() - scan_start).total_seconds()

                    await self.log_worker_info(
                        "reconciliation_cycle_completed",
                        f"Reconciliation cycle completed in {scan_duration:.2f}s",
                        scan_duration=scan_duration
                    )

                    # Wait for next scan interval - wakes up immediately on SIGTERM
                    await self.sleep_unless_stopped(self.scan_interval)

                except Exception as e:
                    await self.log_worker_error(
                        "reconciliation_cycle_failed",
                        e
                    )
                    # Wait before retrying
                    await self.sleep_unless_stopped(10)

        finally:
            self._running = False
            heartbeat_task.cancel()

            # Stop shard assignment heartbeat
            if self._shard_heartbeat_task:
                self._shard_heartbeat_task.cancel()
            if self.shard_assignment:
                await self.shard_assignment.stop_heartbeat()

            await self._cleanup()

    async def reconcile_all_shards(self):
        """Scan and reconcile all assigned shards"""
        logger.debug(f"Starting reconciliation scan for {len(self.assigned_shards)} shards")
        for shard in self.assigned_shards:
            try:
                async with self.acquire_shard_lock(shard):
                    # Bug #16: Scan multiple workflow statuses, not just running
                    await self.reconcile_shard(shard, status='running')
                    await self.reconcile_shard(shard, status='waiting')
            except LockAcquisitionError:
                # Another worker is handling this shard
                logger.debug(f"Could not acquire lock for shard {shard}, skipping")
                continue
            except Exception as e:
                logger.error(f"Error reconciling shard {shard}: {e}", exc_info=True)
                await self.log_worker_error(
                    "shard_reconciliation_failed",
                    e,
                    shard=shard
                )
        logger.debug("Reconciliation scan completed")

    @asynccontextmanager
    async def acquire_shard_lock(self, shard: int):
        """
        Acquire distributed lock for shard reconciliation.

        Uses Redis SET NX EX pattern with unique lock value.
        """
        lock_key = f"{{shard:{shard}}}:reconciliation:lock"
        lock_value = f"{self.config.worker_id}:{uuid.uuid4()}"

        # Try to acquire lock
        acquired = await self.redis.set(
            lock_key.encode(),
            lock_value.encode(),
            nx=True,  # Only set if not exists
            ex=self.lock_ttl  # Expire after TTL
        )

        if not acquired:
            raise LockAcquisitionError(f"Could not acquire lock for shard {shard}")

        logger.debug(f"Acquired reconciliation lock for shard {shard}")

        lock = ReconciliationLock(self.redis, lock_key, lock_value, self.lock_ttl)

        try:
            yield lock
        finally:
            await lock.release()

    async def reconcile_shard(self, shard: int, status: str = 'running'):
        """Reconcile workflows with specific status on a shard (Bug #16)"""
        offset = 0
        shard_workflows_scanned = 0

        while True:
            # Scan for workflows with given status
            workflow_ids = await self.scan_workflows_by_status(shard, status, offset, self.batch_size)

            if not workflow_ids:
                break

            # Reconcile workflows concurrently (with semaphore limit)
            tasks = []
            for workflow_id in workflow_ids:
                task = asyncio.create_task(
                    self._reconcile_workflow_with_semaphore(workflow_id, shard)
                )
                tasks.append(task)

            # Wait for batch to complete
            await asyncio.gather(*tasks, return_exceptions=True)

            shard_workflows_scanned += len(workflow_ids)
            offset += self.batch_size

        logger.debug(f"Shard {shard} status={status} reconciliation: {shard_workflows_scanned} workflows scanned")

    async def _reconcile_workflow_with_semaphore(self, workflow_id: str, shard: int):
        """Reconcile workflow with concurrency control"""
        async with self._reconciliation_semaphore:
            await self.reconcile_workflow(workflow_id, shard)

    async def scan_workflows_by_status(
        self, shard: int, status: str, offset: int, limit: int
    ) -> List[str]:
        """
        Scan for workflows with specific status on a shard (Bug #16).

        Uses sorted set for efficient scanning:
        {shard:N}:workflows:by_status:{status}
        """
        key = f"{{shard:{shard}}}:workflows:by_status:{status}"

        try:
            workflow_ids = await self.redis.zrange(
                key.encode(),
                offset,
                offset + limit - 1
            )

            return [wf_id.decode() for wf_id in workflow_ids]
        except Exception as e:
            logger.error(f"Failed to scan {status} workflows on shard {shard}: {e}")
            return []

    async def reconcile_workflow(self, workflow_id: str, shard: int):
        """
        Reconcile a single workflow.

        Performs all consistency checks and fixes inconsistencies.
        """
        try:
            # Get workflow state
            workflow = await self.get_workflow(workflow_id, shard)
            if not workflow:
                logger.warning(f"Workflow {workflow_id} not found during reconciliation")
                return

            # Bug #10: Use WorkflowStatus enum instead of hardcoded string
            status_bytes = workflow.get(b'status', b'unknown')
            status_str = status_bytes.decode() if isinstance(status_bytes, bytes) else str(status_bytes)

            # a paused run's running tasks still finish - and can still be lost
            if status_str in ("running", "waiting", "scheduled", "paused"):
                await self.detect_lost_tasks(workflow_id)

            if status_str != WorkflowStatus.RUNNING.value:
                return

            # Run consistency checks
            inconsistencies = await self.check_workflow_consistency(workflow_id, workflow, shard)

            if inconsistencies:
                await self.log_worker_warning(
                    "workflow_inconsistency_detected",
                    f"Workflow {workflow_id} has {len(inconsistencies)} inconsistencies",
                    workflow_id=workflow_id,
                    shard=shard,
                    inconsistencies=inconsistencies
                )

                # Fix inconsistencies
                await self.fix_workflow_state(workflow_id, workflow, inconsistencies, shard)

                await self.log_worker_info(
                    "workflow_reconciled",
                    f"Workflow {workflow_id} reconciled successfully",
                    workflow_id=workflow_id,
                    shard=shard,
                    fixes_applied=len(inconsistencies)
                )

        except Exception as e:
            await self.log_worker_error(
                "reconciliation_failed",
                e,
                workflow_id=workflow_id,
                shard=shard
            )

    LOST_GRACE_SECONDS = 60
    # a task whose worker is alive runs under its handler's own limit (a
    # configured default, 600 s for some handlers) - lost only far past it
    LIVE_WORKER_FLOOR_SECONDS = 3600

    @staticmethod
    def attempt_budget(task: Dict) -> float:
        """How long one attempt may run: the task's timeout (field or param;
        300 s when it names none), once per handler call - `extract: json` with
        `invalid_json: {retry: n}` makes up to n + 1 calls in one attempt."""
        from ..core import json_answer
        params = task.get("params") or {}
        try:
            timeout = float(task.get("timeout") or params.get("timeout") or 300)
        except (TypeError, ValueError):
            timeout = 300.0
        calls = (json_answer.retries(params) or 0) + 1 if isinstance(params, dict) else 1
        return timeout * calls

    async def _executor_alive(self, worker_id: Optional[bytes]) -> Optional[bool]:
        """Whether the worker running an attempt is alive (its registry entry);
        None when the attempt does not say which worker runs it."""
        if not worker_id:
            return None
        from ..core.worker_registry import is_alive
        name = worker_id.decode()
        return await is_alive(self.redis, name.split("@")[0].rsplit("-", 1)[0], name)

    async def detect_lost_tasks(self, workflow_id: str) -> List[str]:
        """Fail attempts that can no longer produce a result.

        A task is "running" while its handler executes; handlers enforce the
        task's timeout. Still "running" well past that (timeout + grace) means
        the attempt is lost - its worker died, or its result never arrived.
        Nothing else would ever notice: the workflow waited forever. The attempt
        is recorded as lost and reported like any failure (task:failed with the
        resolved payload), so the RetryWorker retries it or fails the workflow.
        A result that still arrives later is dropped as a duplicate.
        """
        graph = await run_graph.load(self.redis, workflow_id)
        now = datetime.utcnow()
        lost = []
        for task in (graph.tasks if graph else ()):
            task_id = task.get("id")
            if not task_id:
                continue
            key = default_sharding.get_task_key(task_id, workflow_id).encode()
            status, started, executed, execution_id, reported, worker_id = await self.redis.hmget(
                key, [b"status", b"started_at", b"executed_at", b"execution_id", b"lost_execution_id",
                      b"worker_id"])
            if status != b"running" or (execution_id and reported == execution_id):
                continue
            try:
                started_at = datetime.fromisoformat((started or executed or b"").decode())
            except ValueError:
                continue
            age = (now - started_at).total_seconds()
            budget = self.attempt_budget(task)
            # Whether the worker running it is alive decides (audit 0.5.6, E4): a dead
            # one's attempt is lost now (the lifeline killed its process); a live
            # one's only far past its handler's limit - it used to be judged by the
            # task field alone (300 s by default), so a long `params.timeout` or an
            # extract retry was taken for lost and run a second time in parallel
            alive = await self._executor_alive(worker_id)
            if alive is False:
                if age < self.LOST_GRACE_SECONDS:
                    continue
                why = f"its worker {worker_id.decode()} is gone"
            else:
                limit = max(budget, self.LIVE_WORKER_FLOOR_SECONDS) if alive else budget
                if age < limit + self.LOST_GRACE_SECONDS:
                    continue
                why = "its result never arrived" if alive else "the worker died or its result never arrived"

            error = (f"Task attempt lost: still running {age:.0f}s after it started, its time limit is "
                     f"{budget:.0f}s - {why}")
            payload = await resolve_task_parameters(self.redis, json.loads(json.dumps(task)), workflow_id)
            # the lost mark and the failure report in one guarded write: nothing
            # for a run that is gone or archived meanwhile (criterion R5)
            why = await run_guard.write(self.redis, workflow_id, [
                ("HSET", key, b"lost_execution_id", execution_id or b"unknown"),
                ("XADD", default_sharding.get_stream_key("task:failed", workflow_id), "*",
                 b"workflow_id", workflow_id, b"task_id", task_id, b"error", error, b"error_type", b"TaskLost",
                 b"execution_id", execution_id or b"",          # the attempt: one retry for it (E01)
                 b"task", json.dumps(payload), b"worker_id", self.config.worker_id,
                 b"timestamp", now.isoformat())], kind="lost_attempt")
            if why:
                continue
            await finish_attempt(self.redis, workflow_id, task_id, "lost", error,
                                 execution_id=execution_id.decode() if execution_id else None)
            logger.warning(f"Lost task {task_id} in {workflow_id}: {error}")
            lost.append(task_id)
        return lost

    async def get_workflow(self, workflow_id: str, shard: int) -> Optional[Dict]:
        """Get workflow state from Redis"""
        # Bug #1: Fix key pattern to use get_workflow_key helper
        key = default_sharding.get_workflow_key("state", workflow_id)

        try:
            workflow_data = await self.redis.hgetall(key.encode())
            return workflow_data if workflow_data else None
        except Exception as e:
            logger.error(f"Failed to get workflow {workflow_id}: {e}")
            return None

    async def check_workflow_consistency(
        self, workflow_id: str, workflow: Dict, shard: int
    ) -> List[str]:
        """Inconsistencies of a running run, decided by the shared rule
        (core/run_progress.py) on the task statuses - the truth.

        The counters in the run state are a fast copy: completed_tasks and
        failed_tasks belong to the DependencyWorker (guarded by its sets - they
        are never rewritten here: a rewrite racing with its increment counted a
        task twice); the in-flight counters are repaired when they are
        impossible (negative, or more in flight than open tasks).
        """
        inconsistencies = []

        def get_int(key: bytes) -> int:
            val = workflow.get(key, b'0')
            val = val.decode() if isinstance(val, bytes) else val
            try:
                return int(val) if val else 0
            except ValueError:
                return 0

        counts = await run_progress.count_tasks(self.redis, workflow_id)

        # In-flight counters that cannot be right (they used to leak: a timer
        # stayed "scheduled", a signal task "waiting", after the task ended)
        in_flight = {f: get_int(f) for f in (b'running_tasks', b'waiting_tasks', b'scheduled_tasks', b'pending_tasks')}
        if min(in_flight.values()) < 0 or sum(in_flight.values()) > run_progress.open_tasks(counts):
            inconsistencies.append(
                "counters_stale: " + ", ".join(f"{k.decode()}={v}" for k, v in in_flight.items())
                + f" but {run_progress.open_tasks(counts)} open tasks")

        # The hard-fail policy: a failure nothing absorbed (join rules) ends the run
        absorbed_failed, absorbed_cancelled, absorbed_blocked = await run_progress.absorbed(self.redis, workflow_id)
        if get_int(b'failed_tasks') - absorbed_failed > 0:
            inconsistencies.append(
                f"hard_fail_policy: workflow has {get_int(b'failed_tasks') - absorbed_failed} failed tasks "
                f"but status is still 'running'")

        final = run_progress.final_status(counts, absorbed_failed, absorbed_cancelled, absorbed_blocked,
                                          await run_progress.limited(self.redis, workflow_id))
        if final:
            # every task is final but the run was not finished (it used to look
            # for completed == total only: a run with skipped tasks never matched)
            inconsistencies.append(f"completion_undetected: {final}")
        elif counts["running"] - await run_progress.collectors_waiting(self.redis, workflow_id) \
                + counts["waiting"] + counts["scheduled"] == 0 and b"paused_at" not in workflow:
            # tasks are open but nothing runs, waits or sleeps: stuck if no activity
            # (not a paused run: nothing starts there on purpose). A map or loop
            # waiting for its tasks is not work of its own - with none of them
            # running it waited forever ("mapping" counted as running).
            last_activity = await self.get_last_workflow_activity(workflow_id, shard)
            if last_activity:
                idle = (datetime.utcnow() - last_activity).total_seconds()
                if idle > self.zombie_threshold:
                    inconsistencies.append(
                        f"zombie_workflow: no active tasks for {idle:.0f}s "
                        f"(threshold={self.zombie_threshold}s)")
        else:
            progress = run_progress.progress_status(counts)
            if progress in ("waiting", "scheduled"):
                inconsistencies.append(
                    f"status_should_be_{progress}: only {progress} tasks are open "
                    f"but status is 'running'")

        return inconsistencies

    async def fix_workflow_state(
        self, workflow_id: str, workflow: Dict, inconsistencies: List[str], shard: int
    ):
        """Fix workflow state based on detected inconsistencies"""
        def found(prefix):
            return next((i for i in inconsistencies if i.startswith(prefix)), None)

        if found("counters_stale"):
            await self.recalculate_task_counts(workflow_id, shard)

        completion = found("completion_undetected")
        # Apply state fixes (priority order matters)
        if found("hard_fail_policy"):
            await self.mark_workflow_failed(
                workflow_id, shard, reason="Task failure detected during reconciliation")
        elif completion:
            await self.mark_workflow_completed(workflow_id, shard, status=completion.split(": ", 1)[1])
        elif found("zombie_workflow"):
            await self.mark_workflow_failed(
                workflow_id, shard, reason="Workflow stalled with no activity")
        elif found("status_should_be_scheduled"):
            await self.mark_workflow_scheduled(workflow_id, shard)
        elif found("status_should_be_waiting"):
            await self.mark_workflow_waiting(workflow_id, shard)

    async def recalculate_task_counts(self, workflow_id: str, shard: int):
        """Repair the in-flight counters (pending / running / waiting /
        scheduled) from the task statuses (core/run_progress.py).

        completed / failed / skipped / blocked are not rewritten: the
        DependencyWorker owns them (guarded by its sets) - rewriting them while it
        increments one counted that task twice, which can finish a run early.
        """
        try:
            counts = await run_progress.count_tasks(self.redis, workflow_id)
            # guarded: an unconditional HSET created the state of a run purged meanwhile
            if await run_guard.write(self.redis, workflow_id, [run_guard.hset(
                    default_sharding.get_workflow_key("state", workflow_id), {
                        b'pending_tasks': str(counts['pending']).encode(),
                        b'running_tasks': str(counts['running'] + counts['paused']).encode(),
                        b'waiting_tasks': str(counts['waiting']).encode(),
                        b'scheduled_tasks': str(counts['scheduled']).encode(),
                        b'updated_at': datetime.utcnow().isoformat().encode()})]):
                return
            logger.info(f"Recalculated in-flight counters for workflow {workflow_id}: {counts}")
        except Exception as e:
            logger.error(f"Failed to recalculate task counts for {workflow_id}: {e}")

    async def get_workflow_task_ids(self, workflow_id: str, shard: int) -> List[str]:
        """All task ids of a run (core/run_graph.py)."""
        try:
            task_ids = await run_graph.task_ids(self.redis, workflow_id)
            if not task_ids:
                logger.warning(f"No tasks found for {workflow_id}")
            return task_ids

        except Exception as e:
            logger.error(f"Failed to get task IDs for workflow {workflow_id}: {e}")
            return []

    async def get_task(self, task_id: str, workflow_id: str, shard: int) -> Optional[Dict]:
        """Get task state from Redis"""
        # Bug #13: Use helper for task key
        task_key = default_sharding.get_task_key(task_id, workflow_id)

        try:
            task_data = await self.redis.hgetall(task_key.encode())
            return task_data if task_data else None
        except Exception as e:
            logger.error(f"Failed to get task {task_id}: {e}")
            return None

    async def _finish_left_undone(self, workflow_id: str, status: str) -> bool:
        """The status script ran (the run has `status`) but what follows it did
        not - the script failed after its last write, or the process died: the
        run is not in the finished index. Then the follow-up is done now (C4)."""
        from ..core.archive import finished_index_key
        current = await self.redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"status")
        if (current or b"").decode() != status:
            return False
        shard = default_sharding.get_shard(workflow_id)
        return await self.redis.zscore(finished_index_key(shard), workflow_id.encode()) is None

    async def mark_workflow_failed(self, workflow_id: str, shard: int, reason: str):
        """Mark workflow as failed atomically"""
        # Bug #1: Use helper for workflow key
        workflow_key = default_sharding.get_workflow_key("state", workflow_id)

        # Bug #11 & #14: Use Lua script for atomicity and index cleanup
        lua_script = """
        -- Only a run still running (the status this check read) and not paused:
        -- a cancel or a finish written since stays (audit 0.5.6, C4)
        if (redis.call('hget', KEYS[1], 'status') or '') ~= 'running'
            or redis.call('hexists', KEYS[1], 'paused_at') == 1 then return 0 end

        -- Remove from all possible status indices
        for i=2,#KEYS-1 do
            redis.call('zrem', KEYS[i], ARGV[4])
        end

        -- Add to failed index
        redis.call('zadd', KEYS[2], ARGV[5], ARGV[4])

        -- the status last: what this script checks (a retry after a failure part way
        -- repeats the index moves; C4)
        redis.call('hset', KEYS[1],
            'status', ARGV[1],
            'error', ARGV[2],
            'failed_at', ARGV[3],
            'updated_at', ARGV[3])

        return 1
        """

        failed_key = f"{{shard:{shard}}}:workflows:by_status:failed"
        running_key = f"{{shard:{shard}}}:workflows:by_status:running"
        waiting_key = f"{{shard:{shard}}}:workflows:by_status:waiting"
        scheduled_key = f"{{shard:{shard}}}:workflows:by_status:scheduled"
        completed_key = f"{{shard:{shard}}}:workflows:by_status:completed"

        try:
            now = datetime.utcnow()
            written = await self.redis.eval(
                lua_script.encode(),
                6,  # number of keys
                workflow_key.encode(),
                failed_key.encode(),
                running_key.encode(),
                waiting_key.encode(),
                scheduled_key.encode(),
                completed_key.encode(),
                WorkflowStatus.FAILED.value.encode(),
                reason.encode(),
                now.isoformat().encode(),
                workflow_id.encode(),
                str(now.timestamp()).encode()
            )
            if not written and not await self._finish_left_undone(workflow_id, WorkflowStatus.FAILED.value):
                logger.info(f"Workflow {workflow_id} changed since it was checked - left as it is")
                return

            # Bug #8: Fix stream key to use helper
            # Emit workflow:failed event after atomic update succeeds
            await self.redis.xadd(
                default_sharding.get_stream_key("workflow:failed", workflow_id).encode(),
                {
                    b'workflow_id': workflow_id.encode(),
                    b'error': reason.encode(),
                    b'reconciliation': b'true',
                    b'timestamp': now.isoformat().encode()
                }
            )

            await mark_finished(self.redis, workflow_id)      # see mark_workflow_completed
            logger.info(f"Marked workflow {workflow_id} as failed: {reason}")

        except Exception as e:
            logger.error(f"Failed to mark workflow {workflow_id} as failed: {e}")

    async def mark_workflow_completed(self, workflow_id: str, shard: int, status: str = "completed"):
        """Mark workflow as finished with `status` (completed, completed_with_skips,
        ...) atomically - it always wrote "completed"."""
        if status == "failed":
            await self.mark_workflow_failed(workflow_id, shard, reason="All tasks finished, some failed or blocked")
            return
        # Bug #1: Use helper for workflow key
        workflow_key = default_sharding.get_workflow_key("state", workflow_id)

        # Bug #11 & #14: Use Lua script for atomicity and index cleanup
        lua_script = """
        -- Only a run still running (the status this check read) and not paused:
        -- a cancel or a finish written since stays (audit 0.5.6, C4)
        if (redis.call('hget', KEYS[1], 'status') or '') ~= 'running'
            or redis.call('hexists', KEYS[1], 'paused_at') == 1 then return 0 end

        -- Remove from all possible status indices
        for i=2,#KEYS-1 do
            redis.call('zrem', KEYS[i], ARGV[3])
        end

        -- Add to completed index
        redis.call('zadd', KEYS[2], ARGV[4], ARGV[3])

        -- the status last: what this script checks (a retry after a failure part way
        -- repeats the index moves; C4)
        redis.call('hset', KEYS[1],
            'status', ARGV[1],
            'completed_at', ARGV[2],
            'updated_at', ARGV[2])

        return 1
        """

        completed_key = f"{{shard:{shard}}}:workflows:by_status:{status}"
        running_key = f"{{shard:{shard}}}:workflows:by_status:running"
        waiting_key = f"{{shard:{shard}}}:workflows:by_status:waiting"
        scheduled_key = f"{{shard:{shard}}}:workflows:by_status:scheduled"
        failed_key = f"{{shard:{shard}}}:workflows:by_status:failed"

        try:
            now = datetime.utcnow()
            written = await self.redis.eval(
                lua_script.encode(),
                6,  # number of keys
                workflow_key.encode(),
                completed_key.encode(),
                running_key.encode(),
                waiting_key.encode(),
                scheduled_key.encode(),
                failed_key.encode(),
                status.encode(),
                now.isoformat().encode(),
                workflow_id.encode(),
                str(now.timestamp()).encode()
            )
            if not written and not await self._finish_left_undone(workflow_id, status):
                logger.info(f"Workflow {workflow_id} changed since it was checked - left as it is")
                return

            # Bug #8: Fix stream key to use helper
            # Emit workflow:completed event after atomic update succeeds
            await self.redis.xadd(
                default_sharding.get_stream_key("workflow:completed", workflow_id).encode(),
                {
                    b'workflow_id': workflow_id.encode(),
                    b'status': status.encode(),
                    b'reconciliation': b'true',
                    b'timestamp': now.isoformat().encode()
                }
            )
            # finished: into the index the ArchiveWorker reads (it was never
            # added, so a run finished here was never archived)
            await mark_finished(self.redis, workflow_id)

            logger.info(f"Marked workflow {workflow_id} as {status}")

        except Exception as e:
            logger.error(f"Failed to mark workflow {workflow_id} as completed: {e}")

    async def mark_workflow_waiting(self, workflow_id: str, shard: int):
        """Mark workflow as waiting for signals/timers (Bug #6)"""
        workflow_key = default_sharding.get_workflow_key("state", workflow_id)

        # Use Lua script for atomicity and index cleanup
        lua_script = """
        -- Only a run still running (the status this check read) and not paused:
        -- a cancel or a finish written since stays (audit 0.5.6, C4)
        if (redis.call('hget', KEYS[1], 'status') or '') ~= 'running'
            or redis.call('hexists', KEYS[1], 'paused_at') == 1 then return 0 end

        -- Remove from all possible status indices
        for i=2,#KEYS-1 do
            redis.call('zrem', KEYS[i], ARGV[3])
        end

        -- Add to waiting index
        redis.call('zadd', KEYS[2], ARGV[4], ARGV[3])

        -- the status last: what this script checks (a retry after a failure part way
        -- repeats the index moves; C4)
        redis.call('hset', KEYS[1],
            'status', ARGV[1],
            'updated_at', ARGV[2])

        return 1
        """

        waiting_key = f"{{shard:{shard}}}:workflows:by_status:waiting"
        running_key = f"{{shard:{shard}}}:workflows:by_status:running"
        scheduled_key = f"{{shard:{shard}}}:workflows:by_status:scheduled"
        completed_key = f"{{shard:{shard}}}:workflows:by_status:completed"
        failed_key = f"{{shard:{shard}}}:workflows:by_status:failed"

        try:
            now = datetime.utcnow()
            written = await self.redis.eval(
                lua_script.encode(),
                6,  # number of keys
                workflow_key.encode(),
                waiting_key.encode(),
                running_key.encode(),
                scheduled_key.encode(),
                completed_key.encode(),
                failed_key.encode(),
                WorkflowStatus.WAITING.value.encode(),
                now.isoformat().encode(),
                workflow_id.encode(),
                str(now.timestamp()).encode()
            )
            if not written:
                logger.info(f"Workflow {workflow_id} changed since it was checked - left as it is")
                return

            logger.info(f"Marked workflow {workflow_id} as waiting")

        except Exception as e:
            logger.error(f"Failed to mark workflow {workflow_id} as waiting: {e}")

    async def mark_workflow_scheduled(self, workflow_id: str, shard: int):
        """Mark workflow as scheduled (has timer tasks waiting)"""
        workflow_key = default_sharding.get_workflow_key("state", workflow_id)

        # Use Lua script for atomicity and index cleanup
        lua_script = """
        -- Only a run still running (the status this check read) and not paused:
        -- a cancel or a finish written since stays (audit 0.5.6, C4)
        if (redis.call('hget', KEYS[1], 'status') or '') ~= 'running'
            or redis.call('hexists', KEYS[1], 'paused_at') == 1 then return 0 end

        -- Remove from all possible status indices
        for i=2,#KEYS-1 do
            redis.call('zrem', KEYS[i], ARGV[3])
        end

        -- Add to scheduled index
        redis.call('zadd', KEYS[2], ARGV[4], ARGV[3])

        -- the status last: what this script checks (a retry after a failure part way
        -- repeats the index moves; C4)
        redis.call('hset', KEYS[1],
            'status', ARGV[1],
            'updated_at', ARGV[2])

        return 1
        """

        scheduled_key = f"{{shard:{shard}}}:workflows:by_status:scheduled"
        running_key = f"{{shard:{shard}}}:workflows:by_status:running"
        waiting_key = f"{{shard:{shard}}}:workflows:by_status:waiting"
        completed_key = f"{{shard:{shard}}}:workflows:by_status:completed"
        failed_key = f"{{shard:{shard}}}:workflows:by_status:failed"

        try:
            now = datetime.utcnow()
            written = await self.redis.eval(
                lua_script.encode(),
                6,  # number of keys
                workflow_key.encode(),
                scheduled_key.encode(),
                running_key.encode(),
                waiting_key.encode(),
                completed_key.encode(),
                failed_key.encode(),
                WorkflowStatus.SCHEDULED.value.encode(),
                now.isoformat().encode(),
                workflow_id.encode(),
                str(now.timestamp()).encode()
            )
            if not written:
                logger.info(f"Workflow {workflow_id} changed since it was checked - left as it is")
                return

            logger.info(f"Marked workflow {workflow_id} as scheduled")

        except Exception as e:
            logger.error(f"Failed to mark workflow {workflow_id} as scheduled: {e}")

    async def get_last_workflow_activity(
        self, workflow_id: str, shard: int
    ) -> Optional[datetime]:
        """
        Get timestamp of last activity for a workflow.

        The latest of: the state's `updated_at`, its start and resume times, and
        the newest entry of the run's event stream. It used to be `updated_at`
        only - which most runs do not have: the zombie check then skipped the
        run, and a stalled run stayed "running" forever (one for 15 hours).
        """
        workflow_key = default_sharding.get_workflow_key("state", workflow_id)

        try:
            times = []
            for value in await self.redis.hmget(workflow_key.encode(), [
                    b'updated_at', b'resumed_at', b'started_at', b'loaded_at', b'submitted_at']):
                if value:
                    try:
                        times.append(datetime.fromisoformat(value.decode() if isinstance(value, bytes) else value))
                    except ValueError:
                        pass
            newest = await self.redis.xrevrange(
                f"{{shard:{default_sharding.get_shard(workflow_id)}}}:events:{workflow_id}".encode(), count=1)
            if newest:
                entry_id = newest[0][0]
                ms = int((entry_id.decode() if isinstance(entry_id, bytes) else entry_id).split("-")[0])
                times.append(datetime.utcfromtimestamp(ms / 1000))
            return max(times) if times else None
        except Exception as e:
            logger.error(f"Failed to get last activity for workflow {workflow_id}: {e}")
            return None
