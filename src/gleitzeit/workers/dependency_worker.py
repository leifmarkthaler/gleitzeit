"""
Dependency resolution worker for Gleitzeit 0.0.7

Resolves task dependencies within workflow shards for maximum locality.
"""

import asyncio
import json
import logging
import re
from typing import Dict, Any, List, Set, Optional
from datetime import datetime

from .base import BaseWorker, WorkerConfig
from ..core.sharding import default_sharding
from ..core.replay import plan_key
from ..core.workflow_state import (TERMINAL_WORKFLOW_STATUSES, get_workflow_definition,
                                   get_workflow_status, is_workflow_finished)
from ..core.cache import LRUCache
from ..core.events import EventType
from ..core.event_store import EventStore, EventLevel

logger = logging.getLogger(__name__)


class DependencyWorker(BaseWorker):
    """
    Worker that resolves task dependencies after completions.

    Features:
    - Processes task:completed events
    - Resolves dependencies within same shard
    - Emits ready tasks to same shard
    - Maintains dependency graphs in Redis
    """

    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        # Use LRU cache for dependency caching
        cache_size = config.__dict__.get('dependency_cache_size', 500)
        cache_ttl = config.__dict__.get('dependency_cache_ttl', 1800)  # 30 minutes default
        self.dependency_cache = LRUCache(max_size=cache_size, default_ttl=cache_ttl)

    async def on_initialize(self):
        """Initialize dependency resolution resources"""
        # Initialize event store
        self.event_store = EventStore(self.redis, config={
            'max_events_per_workflow': 10000,
            'event_ttl_seconds': 86400 * 30  # 30 days
        })

        logger.info("DependencyWorker initialized")
        logger.info(f"Dependency cache configured: size={self.dependency_cache.max_size}, ttl={self.dependency_cache.default_ttl}s")

    def get_base_streams(self) -> List[str]:
        """Return streams this worker consumes from"""
        # Task failures go to the RetryWorker first; only failures it gives up on
        # (task:permanently_failed) fail the workflow here.
        return ["task:completed", "task:permanently_failed", "workflow:submitted",
                "task:cancelled", "workflow:cancelled", "workflow:resume"]

    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        """Process dependency-related events

        Returns:
            True if message was processed successfully
            False if message should be retried
        """
        workflow_id = data.get('workflow_id')

        if not workflow_id:
            logger.error(f"Missing workflow_id in message {message_id}")
            return True  # Malformed message, ACK to remove

        try:
            if "task:completed" in stream:
                await self.handle_task_completion(workflow_id, data)
            elif "task:permanently_failed" in stream:
                await self.handle_task_failure(workflow_id, data)
            elif "workflow:submitted" in stream:
                await self.handle_workflow_submission(workflow_id, data)
            elif "task:cancelled" in stream:
                await self.handle_task_cancellation(workflow_id, data)
            elif "workflow:cancelled" in stream:
                await self.handle_workflow_cancellation(workflow_id, data)
            elif "workflow:resume" in stream:
                await self.handle_workflow_resume(workflow_id, data)

            return True  # Successfully processed

        except Exception as e:
            logger.error(f"Failed to process dependency message: {e}", exc_info=True)
            # Log to Redis for queryability
            await self.log_worker_error(
                "process_message",
                e,
                workflow_id=workflow_id,
                stream=stream,
                message_id=message_id
            )
            return False  # Retry on exception

    async def handle_workflow_submission(self, workflow_id: str, data: Dict):
        """Process newly submitted workflow"""
        logger.info(f"Processing workflow submission: {workflow_id}")

        # Log INFO: Workflow submission received
        await self.log_worker_info(
            "workflow_submission_received",
            f"Processing workflow submission {workflow_id}",
            workflow_id=workflow_id
        )

        # Check if workflow already failed during validation
        workflow_state_key = default_sharding.get_workflow_key("state", workflow_id)
        workflow_state = await self.redis.hgetall(workflow_state_key.encode())
        workflow_status = workflow_state.get(b"status", b"").decode() if workflow_state else ""

        # If workflow already failed (e.g., validation failure), emit WORKFLOW_FAILED and skip processing
        if workflow_status == "failed":
            logger.info(f"Workflow {workflow_id} already failed (status: {workflow_status}), emitting WORKFLOW_FAILED event")

            await self.event_store.store_event(
                event_type=EventType.WORKFLOW_FAILED,
                workflow_id=workflow_id,
                level=EventLevel.CRITICAL,
                data={
                    'status': 'failed',
                    'error': workflow_state.get(b"error", b"").decode(),
                    'total_tasks': 0,
                    'completed_tasks': 0,
                    'worker_id': self.config.worker_id
                }
            )
            return  # Don't process further

        # Emit workflow started event for successful validation
        await self.event_store.store_event(
            event_type=EventType.WORKFLOW_STARTED,
            workflow_id=workflow_id,
            level=EventLevel.CRITICAL,
            data={
                'worker_id': self.config.worker_id,
                'timestamp': datetime.utcnow().isoformat()
            }
        )

        workflow_data = data.get('workflow')
        if isinstance(workflow_data, str):
            workflow_data = json.loads(workflow_data)

        # Store workflow definition separately (due to size)
        await self.redis.hset(
            default_sharding.get_workflow_key("data", workflow_id).encode(),
            mapping={
                b"workflow": json.dumps(workflow_data).encode()
            }
        )

        # Build dependency graph
        dependency_graph = self.build_dependency_graph(workflow_data)

        # Store dependency graph in Redis
        graph_key = default_sharding.get_workflow_key("dependency:graph", workflow_id)
        for task_id, deps in dependency_graph.items():
            await self.redis.hset(
                graph_key.encode(),
                task_id.encode(),
                json.dumps(deps).encode()
            )

        # A replay reuses results of the original run (see core/replay.py)
        reused, replay_plan = await self._apply_replay_plan(workflow_id, workflow_data)

        # Find and emit initial tasks: no dependencies - or, in a replay, only
        # reused ones (their parameters may reference the reused results)
        if reused:
            initial_tasks = [
                await self.resolve_task_parameters(dict(t), workflow_id)
                for t in workflow_data.get('tasks', [])
                if t['id'] not in reused and all(d in reused for d in dependency_graph.get(t['id'], []))
            ]
        else:
            initial_tasks = self.find_initial_tasks(dependency_graph, workflow_data)
        shard = default_sharding.get_shard(workflow_id)

        for task_data in initial_tasks:
            # Record it as dispatched, like tasks dispatched later on (a failure
            # elsewhere must not mark an executing initial task as blocked)
            await self.redis.sadd(
                default_sharding.get_workflow_key("tasks:running", workflow_id).encode(),
                task_data['id'].encode()
            )

            # Emit task ready event
            await self.event_store.store_event(
                event_type=EventType.TASK_READY,
                workflow_id=workflow_id,
                task_id=task_data['id'],
                level=EventLevel.IMPORTANT,
                data={
                    'is_initial': True,
                    'dependencies': task_data.get('dependencies', [])
                }
            )

            # All tasks go to task:ready stream (including timer tasks)
            # Timer provider will handle the sleeping status
            await self.redis.xadd(
                default_sharding.get_stream_key("task:ready", workflow_id).encode(),
                {
                    b"workflow_id": workflow_id.encode(),
                    b"task_id": task_data['id'].encode(),
                    b"task": json.dumps(task_data).encode(),
                    b"timestamp": datetime.utcnow().isoformat().encode()
                }
            )
            logger.info(f"Emitted initial task {task_data['id']} to shard {shard}")

        # Log INFO: Initial tasks emitted
        await self.log_worker_info(
            "initial_tasks_emitted",
            f"Emitted {len(initial_tasks)} initial tasks for workflow {workflow_id}",
            workflow_id=workflow_id,
            initial_task_count=len(initial_tasks),
            total_task_count=len(workflow_data.get('tasks', []))
        )

        # Store consolidated workflow state (replaces both workflow:state and workflow:status)
        pending_count = len(workflow_data.get('tasks', [])) - len(initial_tasks) - len(reused)
        now = datetime.utcnow().isoformat()

        # Get workflow metadata
        workflow_name = workflow_data.get('name', 'unnamed')
        workflow_description = workflow_data.get('description', '')
        workflow_version = workflow_data.get('version', '1.0.0')

        # Determine initial workflow status based on initial tasks
        # Count task types in initial tasks
        scheduled_count = sum(1 for task in initial_tasks if task.get('protocol', '').startswith('timer/'))
        signal_count = sum(1 for task in initial_tasks if task.get('protocol', '').startswith('signal/'))
        active_count = len(initial_tasks) - scheduled_count - signal_count

        # Determine initial status intelligently
        if active_count > 0:
            # Has actively running tasks
            initial_status = b"running"
            running_count = active_count
            waiting_count = signal_count
        elif signal_count > 0:
            # Only signal tasks (waiting for signals)
            initial_status = b"waiting"
            running_count = 0
            waiting_count = signal_count
        elif scheduled_count > 0:
            # Only scheduled tasks (waiting for timers)
            initial_status = b"scheduled"
            running_count = 0
            waiting_count = 0
        else:
            # No initial tasks (all tasks have dependencies)
            initial_status = b"running"
            running_count = 0
            waiting_count = 0

        await self.redis.hset(
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            mapping={
                # Core workflow info
                b"workflow_id": workflow_id.encode(),
                b"name": workflow_name.encode(),
                b"description": workflow_description.encode(),
                b"version": workflow_version.encode(),

                # Status fields
                b"status": initial_status,
                b"submitted_at": now.encode(),
                b"started_at": now.encode(),

                # Task metrics
                b"total_tasks": str(len(workflow_data.get('tasks', []))).encode(),
                b"completed_tasks": str(len(reused)).encode(),
                b"failed_tasks": b"0",
                b"skipped_tasks": b"0",
                b"blocked_tasks": b"0",
                b"waiting_tasks": str(waiting_count).encode(),
                b"scheduled_tasks": str(scheduled_count).encode(),
                b"pending_tasks": str(pending_count).encode(),
                b"running_tasks": str(running_count).encode(),

                # Worker tracking
                b"worker_id": self.config.worker_id.encode()
            }
        )

        if replay_plan:
            await self.redis.hset(default_sharding.get_workflow_key("state", workflow_id).encode(), mapping={
                b"replay_of": replay_plan[b"replay_of"],
                b"replay_from_task": replay_plan.get(b"from_task", b""),
                b"replay_of_task": replay_plan.get(b"replay_of_task", b""),
                b"replay_definition_changed": replay_plan.get(b"definition_changed", b"0"),
                b"reused_tasks": str(len(reused)).encode(),
            })

        # Add workflow to appropriate status index for reconciliation worker
        shard = default_sharding.get_shard(workflow_id)
        status_str = initial_status.decode()
        status_index_key = f"{{shard:{shard}}}:workflows:by_status:{status_str}"
        await self.redis.zadd(
            status_index_key.encode(),
            {workflow_id.encode(): datetime.utcnow().timestamp()}
        )

        if reused and not initial_tasks:
            await self.check_workflow_completion(workflow_id)   # everything reused

    async def _apply_replay_plan(self, workflow_id: str, workflow_data: Dict):
        """Mark the tasks a replay reuses as completed, with the original's results.

        Returns (ids of reused tasks, the plan hash or {} for a normal run).
        """
        replay_plan = await self.redis.hgetall(plan_key(workflow_id))
        if not replay_plan:
            return set(), {}
        original = replay_plan[b"replay_of"].decode()
        reuse = json.loads(replay_plan.get(b"reuse", b"{}"))      # key -> original task id
        by_key = {t.get('key', t['id']): t['id'] for t in workflow_data.get('tasks', [])}
        reused = set()
        now = datetime.utcnow().isoformat().encode()
        for key, source_task_id in reuse.items():
            task_id = by_key.get(key)
            if not task_id:
                continue
            result = await self.redis.hget(
                default_sharding.get_task_key(source_task_id, original).encode(), b"result")
            if result is None:
                continue   # original result gone: run it instead
            await self.redis.hset(default_sharding.get_task_key(task_id, workflow_id).encode(), mapping={
                b"status": b"completed",
                b"result": result,
                b"completed_at": now,
                b"reused_from": f"{original}/{source_task_id}".encode(),
                b"workflow_id": workflow_id.encode(),
            })
            await self.redis.sadd(default_sharding.get_workflow_key("tasks:completed", workflow_id).encode(),
                                  task_id.encode())
            reused.add(task_id)
        logger.info(f"Replay {workflow_id} of {original}: reusing {len(reused)} task result(s)")
        return reused, replay_plan

    async def handle_task_completion(self, workflow_id: str, data: Dict):
        """Handle task completion and resolve dependencies"""
        task_id = data.get('task_id')
        logger.info(f"Processing task completion: {task_id} from workflow {workflow_id}")

        # Log DEBUG: Task completion received
        await self.log_worker_debug(
            "task_completion_received",
            f"Processing task completion {task_id}",
            workflow_id=workflow_id,
            task_id=task_id
        )

        # Check if task is already completed to prevent duplicate processing
        completed_key = default_sharding.get_workflow_key("tasks:completed", workflow_id)
        was_added = await self.redis.sadd(completed_key.encode(), task_id.encode())

        if not was_added:
            # Task already processed, skip to avoid double-counting
            logger.debug(f"Task {task_id} already completed, skipping duplicate processing")
            return

        # Update completed tasks count in consolidated state
        await self.redis.hincrby(
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            b"completed_tasks",
            1
        )

        # Decrement running tasks
        await self.redis.hincrby(
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            b"running_tasks",
            -1
        )

        # A finished workflow (e.g. failed because another branch failed for good)
        # must not start new tasks or have its final status recomputed.
        if await is_workflow_finished(self.redis, workflow_id):
            logger.info(f"Task {task_id} completed after workflow {workflow_id} finished - not dispatching dependents")
            return

        # Get dependency graph (all on same shard!)
        graph_key = default_sharding.get_workflow_key("dependency:graph", workflow_id)
        raw_graph = await self.redis.hgetall(graph_key.encode())

        if not raw_graph:
            logger.warning(f"No dependency graph found for workflow {workflow_id}")
            return

        # Parse dependency graph
        dependency_graph = {}
        for tid, deps in raw_graph.items():
            dependency_graph[tid.decode()] = json.loads(deps.decode())

        # Find newly ready tasks
        ready_tasks = await self.find_ready_tasks(
            workflow_id,
            task_id,
            dependency_graph
        )

        # Emit ready tasks to same shard
        if ready_tasks:
            shard = default_sharding.get_shard(workflow_id)

            # Log INFO: Dependencies resolved
            await self.log_worker_info(
                "dependencies_resolved",
                f"Resolved {len(ready_tasks)} newly ready tasks after {task_id} completion",
                workflow_id=workflow_id,
                task_id=task_id,
                ready_task_count=len(ready_tasks)
            )

            for ready_task_id in ready_tasks:
                # Get task data
                workflow_data = await self.redis.hget(
                    default_sharding.get_workflow_key("data", workflow_id).encode(),
                    b"workflow"
                )

                if workflow_data:
                    workflow = json.loads(workflow_data)
                    task_data = self.find_task_by_id(workflow, ready_task_id)

                    if task_data:
                        # Resolve parameters before emitting
                        resolved_task = await self.resolve_task_parameters(
                            task_data.copy(),
                            workflow_id
                        )

                        # Emit task ready event
                        await self.event_store.store_event(
                            event_type=EventType.TASK_READY,
                            workflow_id=workflow_id,
                            task_id=ready_task_id,
                            level=EventLevel.IMPORTANT,
                            data={
                                'is_initial': False,
                                'triggered_by': task_id,  # Fixed: was using undefined completed_task_id
                                'dependencies': task_data.get('dependencies', [])
                            }
                        )

                        # All tasks go to task:ready stream (including timer tasks)
                        # Timer provider will handle the sleeping status
                        await self.redis.xadd(
                            default_sharding.get_stream_key("task:ready", workflow_id).encode(),
                            {
                                b"workflow_id": workflow_id.encode(),
                                b"task_id": ready_task_id.encode(),
                                b"task": json.dumps(resolved_task).encode(),
                                b"timestamp": datetime.utcnow().isoformat().encode()
                            }
                        )
                        logger.info(f"Emitted ready task {ready_task_id} to shard {shard}")

        # Check if workflow is complete
        await self.check_workflow_completion(workflow_id)

        # Check if workflow status should be updated based on remaining tasks
        await self.check_workflow_status_transition(workflow_id)

    async def handle_task_failure(self, workflow_id: str, data: Dict):
        """Handle a task that failed for good (retries exhausted or not retryable).

        Called for task:permanently_failed, emitted by the RetryWorker.
        """
        task_id = data.get('task_id')
        logger.info(f"Processing task failure: {task_id} from workflow {workflow_id}")

        # Update failed tasks count in consolidated state
        await self.redis.hincrby(
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            b"failed_tasks",
            1
        )

        # Decrement running tasks
        await self.redis.hincrby(
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            b"running_tasks",
            -1
        )

        # Mark task as failed in the failed set
        await self.redis.sadd(
            default_sharding.get_workflow_key("tasks:failed", workflow_id).encode(),
            task_id.encode()
        )

        # HARD FAIL POLICY: Immediately fail the workflow on first task failure
        # Get current workflow status
        workflow_state = await self.redis.hgetall(
            default_sharding.get_workflow_key("state", workflow_id).encode()
        )
        current_status = workflow_state.get(b"status", b"unknown").decode()

        # Only fail workflow if it's still active (not already failed/completed/cancelled)
        # Active states: running, waiting, scheduled, paused, pending
        if current_status not in TERMINAL_WORKFLOW_STATUSES:
            logger.warning(f"Task {task_id} failed - applying HARD FAIL policy for workflow {workflow_id}")

            total_tasks = int(workflow_state.get(b"total_tasks", b"0").decode())
            completed_tasks = int(workflow_state.get(b"completed_tasks", b"0").decode())
            failed_tasks = int(workflow_state.get(b"failed_tasks", b"0").decode())

            # Tasks that will never run now get an explicit "blocked" status
            blocked = await self._block_unstarted_tasks(workflow_id, task_id)
            blocked_count = len(blocked)

            # Update workflow status to failed immediately
            await self.redis.hset(
                default_sharding.get_workflow_key("state", workflow_id).encode(),
                mapping={
                    b"status": b"failed",
                    b"completed_at": datetime.utcnow().isoformat().encode(),
                    b"blocked_tasks": str(blocked_count).encode(),
                    b"pending_tasks": b"0",
                    b"running_tasks": b"0"
                }
            )

            # Emit workflow failed event
            await self.event_store.store_event(
                event_type=EventType.WORKFLOW_FAILED,
                workflow_id=workflow_id,
                level=EventLevel.CRITICAL,
                data={
                    'status': 'failed',
                    'failed_task_id': task_id,
                    'total_tasks': total_tasks,
                    'completed_tasks': completed_tasks,
                    'failed_tasks': failed_tasks,
                    'blocked_tasks': blocked_count,
                    'reason': 'hard_fail_policy',
                    'worker_id': self.config.worker_id
                }
            )

            logger.info(f"Workflow {workflow_id} marked as FAILED due to task {task_id} failure (hard fail policy)")
        else:
            # Workflow already completed/failed, just check for final status
            await self.check_workflow_completion(workflow_id)

    async def _block_unstarted_tasks(self, workflow_id: str, failed_task_id: str) -> List[str]:
        """Mark every task of a failed workflow that will never run as "blocked".

        That is: tasks never dispatched, and dispatched tasks only waiting for a
        retry (the TimerWorker drops retries of finished workflows). Tasks that are
        executing right now are left alone - they finish normally.
        """
        graph = await self.redis.hgetall(
            default_sharding.get_workflow_key("dependency:graph", workflow_id).encode())
        all_tasks = {k.decode() for k in graph}

        def members(name):
            return default_sharding.get_workflow_key(name, workflow_id).encode()

        done = {t.decode() for t in await self.redis.smembers(members("tasks:completed"))}
        done |= {t.decode() for t in await self.redis.smembers(members("tasks:failed"))}
        dispatched = {t.decode() for t in await self.redis.smembers(members("tasks:running"))}

        blocked = []
        reason = f"Workflow failed: task {failed_task_id} failed permanently".encode()
        for tid in sorted(all_tasks - done - {failed_task_id}):
            task_key = default_sharding.get_task_key(tid, workflow_id).encode()
            if tid in dispatched:
                state = await self.redis.hmget(task_key, [b"status", b"timer_type"])
                waiting_for_retry = state[0] == b"scheduled" and state[1] == b"retry"
                if not waiting_for_retry:
                    continue  # executing - let it finish
            await self.redis.hset(task_key, mapping={
                b"status": b"blocked",
                b"blocked_by": failed_task_id.encode(),
                b"blocked_reason": reason,
                b"workflow_id": workflow_id.encode(),
            })
            await self.redis.sadd(members("tasks:blocked"), tid.encode())
            blocked.append(tid)
        return blocked

    async def handle_workflow_resume(self, workflow_id: str, data: Dict):
        """Resume a failed workflow: run its failed tasks again (all, or the given ones).

        Undoes what the failure did - tasks blocked because of the retried tasks
        are unblocked, the workflow is "running" again - and dispatches every task
        that can run now. Blocks by a validation (on_failure: block) stay, as do
        tasks downstream of failed tasks that are not retried.
        """
        if await get_workflow_status(self.redis, workflow_id) != "failed":
            logger.info(f"Not resuming {workflow_id}: it is not failed")
            return

        def key(name):
            return default_sharding.get_workflow_key(name, workflow_id).encode()

        def members(raw):
            return {m.decode() for m in raw}

        failed = members(await self.redis.smembers(key("tasks:failed")))
        requested = set(json.loads(data.get("task_ids") or "[]"))
        retry = (failed & requested) if requested else failed
        if not retry:
            logger.info(f"Not resuming {workflow_id}: none of {sorted(requested)} failed")
            return

        graph = {k.decode(): json.loads(v) for k, v in
                 (await self.redis.hgetall(key("dependency:graph"))).items()}
        completed = members(await self.redis.smembers(key("tasks:completed")))
        blocked = members(await self.redis.smembers(key("tasks:blocked")))

        # Everything downstream of a task that stays failed can still never run
        doomed = failed - retry
        changed = True
        while changed:
            changed = False
            for tid, deps in graph.items():
                if tid not in doomed and doomed.intersection(deps):
                    doomed.add(tid)
                    changed = True

        unblock = set()
        for tid in blocked - doomed:
            blocked_by = await self.redis.hget(default_sharding.get_task_key(tid, workflow_id).encode(),
                                               b"blocked_by")
            causes = set((blocked_by or b"").decode().split(",")) - {""}
            if causes and causes <= failed:      # blocked by a failure (not by a validation)
                unblock.add(tid)

        # Reset the tasks that will run again
        for tid in retry | unblock:
            task_key = default_sharding.get_task_key(tid, workflow_id).encode()
            await self.redis.hdel(task_key, b"error", b"last_error", b"failed_at", b"completed_at",
                                  b"blocked_by", b"blocked_reason")
            await self.redis.hset(task_key, mapping={b"status": b"pending", b"retry_count": b"0",
                                                     b"workflow_id": workflow_id.encode()})
        if retry:
            await self.redis.srem(key("tasks:failed"), *retry)
        if unblock:
            await self.redis.srem(key("tasks:blocked"), *unblock)
        await self.redis.srem(key("tasks:running"), *(retry | unblock))  # so they can be claimed again

        state_key = key("state")
        await self.redis.hdel(state_key, b"completed_at")
        await self.redis.hset(state_key, mapping={
            b"status": b"running",
            b"failed_tasks": str(len(failed - retry)).encode(),
            b"blocked_tasks": str(len(blocked - unblock)).encode(),
        })
        shard = default_sharding.get_shard(workflow_id)
        await self.redis.zrem(f"{{shard:{shard}}}:workflows:by_status:failed".encode(), workflow_id.encode())
        await self.redis.zadd(f"{{shard:{shard}}}:workflows:by_status:running".encode(),
                              {workflow_id.encode(): datetime.utcnow().timestamp()})

        # Dispatch what can run now; the rest follows when its dependencies complete
        workflow = await get_workflow_definition(self.redis, workflow_id) or {}
        dispatched = []
        for tid in sorted(retry | unblock):
            if not all(dep in completed for dep in graph.get(tid, [])):
                continue
            if not await self.redis.sadd(key("tasks:running"), tid.encode()):
                continue
            task_def = self.find_task_by_id(workflow, tid)
            if not task_def:
                continue
            resolved = await self.resolve_task_parameters(task_def.copy(), workflow_id)
            await self.redis.xadd(
                default_sharding.get_stream_key("task:ready", workflow_id).encode(),
                {
                    b"workflow_id": workflow_id.encode(),
                    b"task_id": tid.encode(),
                    b"task": json.dumps(resolved).encode(),
                    b"timestamp": datetime.utcnow().isoformat().encode(),
                },
            )
            await self.redis.hincrby(state_key, b"running_tasks", 1)
            dispatched.append(tid)

        await self.event_store.store_event(
            event_type=EventType.WORKFLOW_RESUMED,
            workflow_id=workflow_id,
            level=EventLevel.IMPORTANT,
            data={"retried_tasks": sorted(retry), "unblocked_tasks": sorted(unblock),
                  "dispatched_tasks": dispatched},
        )
        logger.info(f"Resumed workflow {workflow_id}: retrying {sorted(retry)}, "
                    f"unblocked {len(unblock)}, dispatched {len(dispatched)}")

    async def find_ready_tasks(
        self,
        workflow_id: str,
        completed_task_id: str,
        dependency_graph: Dict[str, List[str]]
    ) -> List[str]:
        """Find tasks that are now ready after a completion"""
        ready_tasks = []
        completed_set = await self.redis.smembers(
            default_sharding.get_workflow_key("tasks:completed", workflow_id).encode()
        )
        completed_tasks = {t.decode() for t in completed_set}

        # Also get failed tasks to check if dependencies have failed
        failed_set = await self.redis.smembers(
            default_sharding.get_workflow_key("tasks:failed", workflow_id).encode()
        )
        failed_tasks = {t.decode() for t in failed_set}

        # Check each task's dependencies
        for task_id, dependencies in dependency_graph.items():
            if task_id in completed_tasks:
                continue  # Already completed

            # Check if this task depends on the completed task
            if completed_task_id in dependencies:
                # Check if any dependency has failed
                failed_deps = [dep for dep in dependencies if dep in failed_tasks]
                if failed_deps:
                    # Mark task as blocked due to failed dependency
                    logger.info(f"Task {task_id} blocked due to failed dependencies: {failed_deps}")

                    # Log WARNING: Task blocked due to failed dependency
                    await self.log_worker_warning(
                        "task_blocked_failed_dependency",
                        f"Task {task_id} blocked due to failed dependencies: {', '.join(failed_deps)}",
                        workflow_id=workflow_id,
                        task_id=task_id,
                        failed_dependencies=failed_deps
                    )
                    await self.redis.sadd(
                        default_sharding.get_workflow_key("tasks:blocked", workflow_id).encode(),
                        task_id.encode()
                    )
                    await self.redis.hset(
                        default_sharding.get_task_key(task_id, workflow_id).encode(),
                        mapping={
                            b"status": b"blocked",
                            b"blocked_by": ','.join(failed_deps).encode(),
                            b"blocked_reason": f"Dependencies failed: {', '.join(failed_deps)}".encode()
                        }
                    )
                    # Update blocked count in consolidated state
                    await self.redis.hincrby(
                        default_sharding.get_workflow_key("state", workflow_id).encode(),
                        b"blocked_tasks",
                        1
                    )
                    # Decrement pending tasks
                    await self.redis.hincrby(
                        default_sharding.get_workflow_key("state", workflow_id).encode(),
                        b"pending_tasks",
                        -1
                    )
                    continue

                # Check if all dependencies are satisfied
                if all(dep in completed_tasks for dep in dependencies):
                    # Validation outcome: None (run it), or "skipped" / "blocked" /
                    # "failed" (status already recorded by the check)
                    outcome = await self._check_validation_dependencies(
                        workflow_id, task_id, dependencies
                    )

                    if outcome in ("skipped", "blocked"):
                        # Resolved without running: resolve everything downstream
                        # the same way, so the workflow can finish.
                        await self._resolve_without_running(
                            workflow_id, task_id, outcome, dependency_graph)
                        continue
                    if outcome == "failed":
                        continue  # RetryWorker -> permanent failure -> workflow fails

                    # Claim the task atomically: SADD returns 1 only for the caller
                    # that added it. (A separate SISMEMBER + SADD let two
                    # dependencies completing at the same time both dispatch it.)
                    claimed = await self.redis.sadd(
                        default_sharding.get_workflow_key("tasks:running", workflow_id).encode(),
                        task_id.encode()
                    )

                    if claimed:
                        ready_tasks.append(task_id)

                        # Get workflow data to check task protocol
                        workflow_data = await self.redis.hget(
                            default_sharding.get_workflow_key("data", workflow_id).encode(),
                            b"workflow"
                        )

                        # Determine which counter to update based on task protocol
                        counter_field = b"running_tasks"
                        if workflow_data:
                            workflow = json.loads(workflow_data)
                            task_def = self.find_task_by_id(workflow, task_id)
                            if task_def:
                                protocol = task_def.get('protocol', '')
                                if protocol.startswith('timer/'):
                                    counter_field = b"scheduled_tasks"
                                elif protocol.startswith('signal/'):
                                    counter_field = b"waiting_tasks"

                        # Update appropriate task count in consolidated state
                        await self.redis.hincrby(
                            default_sharding.get_workflow_key("state", workflow_id).encode(),
                            counter_field,
                            1
                        )
                        # Decrement pending tasks
                        await self.redis.hincrby(
                            default_sharding.get_workflow_key("state", workflow_id).encode(),
                            b"pending_tasks",
                            -1
                        )

        return ready_tasks

    # How each task status counts for the workflow's *in-progress* status
    _ACTIVE_TASK_STATUSES = {"pending", "queued", "routed", "validating", "executing", "running",
                             "retry_pending", "rewound", ""}
    _DONE_TASK_STATUSES = {"completed", "failed", "cancelled", "skipped", "blocked"}

    async def compute_workflow_status(self, workflow_id: str) -> tuple[Optional[str], Dict[str, int]]:
        """
        Compute the in-progress status of a workflow from its tasks' states.

        Returns (status, counts). status is one of "running", "waiting",
        "scheduled", "paused" - or None when there is nothing to change: the
        workflow definition can't be read, or every task is done (finishing a
        workflow is check_workflow_completion's job, not this one's).
        """
        counts = {"active": 0, "waiting": 0, "scheduled": 0, "paused": 0, "done": 0}

        workflow = await get_workflow_definition(self.redis, workflow_id)
        tasks = (workflow or {}).get("tasks", [])
        if not tasks:
            # Don't invent a status from missing data (this used to return "pending"
            # for every workflow because it read a key that is never written).
            return None, counts

        for task in tasks:
            task_id = task.get("id")
            if not task_id:
                continue
            raw = await self.redis.hget(
                default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
            status = raw.decode() if raw else None

            if status is None:
                # Not started yet - timers/signals will wait, everything else will run
                protocol = task.get("protocol", "")
                if protocol.startswith("timer/"):
                    counts["scheduled"] += 1
                elif protocol.startswith("signal/"):
                    counts["waiting"] += 1
                else:
                    counts["active"] += 1
            elif status in self._DONE_TASK_STATUSES:
                counts["done"] += 1
            elif status in ("waiting", "waiting_signal"):
                counts["waiting"] += 1
            elif status in ("scheduled", "sleeping"):
                counts["scheduled"] += 1
            elif status == "paused":
                counts["paused"] += 1
            else:  # pending, queued, executing, running, ... and anything unknown
                counts["active"] += 1

        if counts["active"]:
            return "running", counts
        if counts["waiting"]:
            return "waiting", counts      # waiting for a signal (possibly timers too)
        if counts["scheduled"]:
            return "scheduled", counts    # only timers / retry delays left
        if counts["paused"]:
            return "paused", counts
        return None, counts               # all done - check_workflow_completion decides

    async def check_workflow_status_transition(self, workflow_id: str):
        """Check if workflow status should transition based on actual task states (stateless)"""
        try:
            # Get current workflow state
            state_key = default_sharding.get_workflow_key("state", workflow_id)
            workflow_state = await self.redis.hgetall(state_key.encode())

            if not workflow_state:
                return

            current_status = workflow_state.get(b"status", b"running").decode()

            # Only check transitions for active workflows
            if current_status not in ["running", "waiting", "scheduled", "pending", "paused"]:
                return

            # Compute workflow status from actual task states
            new_status, task_counts = await self.compute_workflow_status(workflow_id)

            # Update status if it changed
            if new_status is not None and new_status != current_status:
                shard = default_sharding.get_shard(workflow_id)
                logger.info(
                    f"Transitioning workflow {workflow_id} from {current_status} to {new_status} "
                    f"(task counts: {task_counts})"
                )

                # Update workflow status
                await self.redis.hset(
                    state_key.encode(),
                    b"status",
                    new_status.encode()
                )

                # Update status indices
                old_index = f"{{shard:{shard}}}:workflows:by_status:{current_status}"
                new_index = f"{{shard:{shard}}}:workflows:by_status:{new_status}"

                # Remove from old index and add to new index
                await self.redis.zrem(old_index.encode(), workflow_id.encode())
                await self.redis.zadd(
                    new_index.encode(),
                    {workflow_id.encode(): datetime.utcnow().timestamp()}
                )

        except Exception as e:
            logger.error(f"Failed to check workflow status transition for {workflow_id}: {e}")

    async def check_workflow_completion(self, workflow_id: str):
        """Check if workflow is complete, including skipped and blocked tasks"""
        # Read from consolidated state
        status = await self.redis.hgetall(default_sharding.get_workflow_key("state", workflow_id).encode())

        # Already finished: keep the final status (don't re-emit completion events)
        if status and status.get(b"status", b"").decode() in TERMINAL_WORKFLOW_STATUSES:
            return

        if status:
            total = int(status.get(b"total_tasks", b"0").decode())
            completed = int(status.get(b"completed_tasks", b"0").decode())

            # Count skipped and blocked tasks
            skipped_set = await self.redis.smembers(
                default_sharding.get_workflow_key("tasks:skipped", workflow_id).encode()
            )
            blocked_set = await self.redis.smembers(
                default_sharding.get_workflow_key("tasks:blocked", workflow_id).encode()
            )
            failed_set = await self.redis.smembers(
                default_sharding.get_workflow_key("tasks:failed", workflow_id).encode()
            )

            skipped_count = len(skipped_set)
            blocked_count = len(blocked_set)
            failed_count = len(failed_set)

            # Workflow is complete when all tasks are either completed, skipped, blocked, or failed
            accounted_tasks = completed + skipped_count + blocked_count + failed_count

            if accounted_tasks >= total and total > 0:
                # Determine overall workflow status
                if failed_count > 0:
                    workflow_status = b"failed"
                    logger.info(f"Workflow {workflow_id} failed with {failed_count} failed tasks")
                elif blocked_count > 0:
                    # Blocked tasks prevent workflow completion - similar to failed
                    workflow_status = b"failed"
                    logger.info(f"Workflow {workflow_id} failed with {blocked_count} blocked tasks")
                elif skipped_count > 0:
                    workflow_status = b"completed_with_skips"
                    logger.info(f"Workflow {workflow_id} completed with {skipped_count} skipped tasks")
                else:
                    workflow_status = b"completed"
                    logger.info(f"Workflow {workflow_id} completed successfully!")

                # Find the maximum completed_at timestamp from all tasks to use as workflow completion time
                # This ensures the workflow completed_at is never before any task completed_at
                workflow_completed_at = None
                try:
                    # Get all task IDs for this workflow
                    shard = default_sharding.get_shard(workflow_id)
                    graph_key = f"{{shard:{shard}}}:workflow:dependency:graph:{workflow_id}"
                    graph_data = await self.redis.hgetall(graph_key.encode())

                    task_ids = [k.decode() for k in graph_data.keys()] if graph_data else []

                    # Get completed_at for each task
                    max_timestamp = None
                    for task_id in task_ids:
                        task_key = default_sharding.get_task_key(task_id, workflow_id)
                        task_completed_at = await self.redis.hget(task_key.encode(), b"completed_at")
                        if task_completed_at:
                            task_timestamp_str = task_completed_at.decode()
                            try:
                                task_timestamp = datetime.fromisoformat(task_timestamp_str)
                                if max_timestamp is None or task_timestamp > max_timestamp:
                                    max_timestamp = task_timestamp
                            except:
                                pass

                    # Use the maximum task completion time, or current time if no tasks have completed_at
                    if max_timestamp:
                        workflow_completed_at = max_timestamp.isoformat()
                    else:
                        workflow_completed_at = datetime.utcnow().isoformat()

                except Exception as e:
                    logger.warning(f"Failed to determine workflow completion time from tasks: {e}")
                    workflow_completed_at = datetime.utcnow().isoformat()

                # Emit workflow completion event
                event_type = EventType.WORKFLOW_FAILED if workflow_status == b"failed" else EventType.WORKFLOW_COMPLETED
                await self.event_store.store_event(
                    event_type=event_type,
                    workflow_id=workflow_id,
                    level=EventLevel.CRITICAL,
                    data={
                        'status': workflow_status.decode(),
                        'total_tasks': total,
                        'completed_tasks': completed,
                        'skipped_tasks': skipped_count,
                        'blocked_tasks': blocked_count,
                        'failed_tasks': failed_count,
                        'worker_id': self.config.worker_id
                    }
                )

                # Update workflow status in consolidated state
                await self.redis.hset(
                    default_sharding.get_workflow_key("state", workflow_id).encode(),
                    mapping={
                        b"status": workflow_status,
                        b"completed_at": workflow_completed_at.encode(),
                        b"completed_tasks": str(completed).encode(),
                        b"skipped_tasks": str(skipped_count).encode(),
                        b"blocked_tasks": str(blocked_count).encode(),
                        b"failed_tasks": str(failed_count).encode(),
                        b"running_tasks": b"0",  # All tasks done
                        b"pending_tasks": b"0"   # All tasks done
                    }
                )

                # Emit workflow completion event
                shard = default_sharding.get_shard(workflow_id)
                await self.redis.xadd(
                    default_sharding.get_stream_key("workflow:completed", workflow_id).encode(),
                    {
                        b"workflow_id": workflow_id.encode(),
                        b"timestamp": datetime.utcnow().isoformat().encode()
                    }
                )

    def build_dependency_graph(self, workflow: Dict) -> Dict[str, List[str]]:
        """Build dependency graph from workflow definition"""
        graph = {}
        tasks = workflow.get('tasks', [])

        for task in tasks:
            task_id = task.get('id', task.get('name'))
            dependencies = task.get('dependencies', [])
            graph[task_id] = dependencies

        return graph

    def find_initial_tasks(self, dependency_graph: Dict, workflow: Dict) -> List[Dict]:
        """Find tasks with no dependencies"""
        initial_tasks = []
        tasks = workflow.get('tasks', [])

        for task in tasks:
            task_id = task.get('id', task.get('name'))
            if not dependency_graph.get(task_id, []):
                initial_tasks.append(task)

        return initial_tasks

    def find_task_by_id(self, workflow: Dict, task_id: str) -> Optional[Dict]:
        """Find task data by ID"""
        for task in workflow.get('tasks', []):
            if task.get('id', task.get('name')) == task_id:
                return task
        return None

    async def _task_keys(self, workflow_id: str) -> Dict[str, str]:
        """{user task id: internal task id} for a workflow."""
        workflow = await get_workflow_definition(self.redis, workflow_id)
        return {t['key']: t['id'] for t in (workflow or {}).get('tasks', []) if t.get('key')}

    async def resolve_task_parameters(self, task: Dict, workflow_id: str) -> Dict:
        """
        Resolve parameter references in task parameters.

        Supports ${task_id.field} syntax to reference results from other tasks.
        Also automatically injects dependency results as 'inputs' for convenience.

        Args:
            task: Task dictionary with params to resolve
            workflow_id: ID of the workflow

        Returns:
            Task with resolved parameters
        """
        params = task.get('params', {})
        resolved_params = await self._substitute_parameters(params, workflow_id)
        task['params'] = resolved_params

        # Also resolve in args if present
        if 'args' in params:
            resolved_args = []
            for arg in params.get('args', []):
                resolved_arg = await self._substitute_parameters(arg, workflow_id)
                # If the resolved arg is a dict/list, JSON encode it for command line
                if isinstance(resolved_arg, (dict, list)):
                    resolved_arg = json.dumps(resolved_arg)
                resolved_args.append(resolved_arg)
            task['params']['args'] = resolved_args

        # Automatically inject dependency results as inputs, keyed by the id the
        # user gave each dependency (inputs["fetch"]), not the internal UUID
        dependencies = task.get('dependencies', [])
        if dependencies:
            inputs = task['params'].get('inputs', {})
            id_to_key = {v: k for k, v in (await self._task_keys(workflow_id)).items()}

            # Fetch results from each dependency
            for dep_id in dependencies:
                dep_key = id_to_key.get(dep_id, dep_id)
                task_status = await self.redis.hgetall(
                    default_sharding.get_task_key(dep_id, workflow_id).encode()
                )

                if task_status and b'result' in task_status:
                    # Parse the result
                    try:
                        result_data = json.loads(task_status[b'result'].decode())
                        inputs[dep_key] = result_data
                        logger.debug(f"Injected {dep_key} result into inputs for task {task.get('id')}")
                    except json.JSONDecodeError:
                        # If result is not JSON, add as string
                        inputs[dep_key] = task_status[b'result'].decode()

            # Update task params with inputs
            if inputs:
                task['params']['inputs'] = inputs

        return task

    async def _substitute_parameters(self, obj: Any, workflow_id: str) -> Any:
        """
        Recursively substitute parameter references in an object.

        Args:
            obj: Object to process (str, dict, list, or other)
            workflow_id: ID of the workflow

        Returns:
            Object with all parameter references resolved
        """
        if isinstance(obj, str):
            return await self._substitute_string_parameters(obj, workflow_id)
        elif isinstance(obj, dict):
            result = {}
            for k, v in obj.items():
                result[k] = await self._substitute_parameters(v, workflow_id)
            return result
        elif isinstance(obj, list):
            result = []
            for item in obj:
                result.append(await self._substitute_parameters(item, workflow_id))
            return result
        else:
            return obj

    async def _substitute_string_parameters(self, text: str, workflow_id: str) -> Any:
        """
        Substitute parameter references in a string.

        Args:
            text: String that may contain ${...} references
            workflow_id: ID of the workflow

        Returns:
            Resolved value (may be string or actual referenced object)
        """
        # Pattern for ${task-id.field} references
        pattern = r'\$\{([^}]+)\}'
        matches = re.findall(pattern, text)

        if not matches:
            return text

        for match in matches:
            ref_value = await self._resolve_reference(match, workflow_id)

            if ref_value is not None:
                # If entire string is just the reference, return actual value
                if text == f"${{{match}}}":
                    logger.info(f"Parameter substitution: ${{{match}}} -> {ref_value}")
                    return ref_value
                # Otherwise, do string replacement
                else:
                    replacement = json.dumps(ref_value) if not isinstance(ref_value, str) else ref_value
                    logger.info(f"Parameter substitution in string: ${{{match}}} -> {replacement}")
                    text = text.replace(f"${{{match}}}", replacement)

        return text

    async def _resolve_reference(self, reference: str, workflow_id: str) -> Any:
        """
        Resolve a single parameter reference.

        Args:
            reference: Reference string (e.g., "task1.result")
            workflow_id: ID of the workflow

        Returns:
            Resolved value or None if not found
        """
        parts = reference.split('.')
        # References use the user's task id (${fetch.status}); a raw UUID also works
        ref_task_id = (await self._task_keys(workflow_id)).get(parts[0], parts[0])
        field_path = parts[1:]

        # Get task result from Redis
        task_status = await self.redis.hgetall(default_sharding.get_task_key(ref_task_id, workflow_id).encode())

        if not task_status or b'result' not in task_status:
            logger.warning(f"Referenced task {ref_task_id} not found or has no result")
            return None

        # Parse the result
        result_data = json.loads(task_status[b'result'].decode())

        # ${task} is the whole result. A leading ".result" that is not a key of the
        # result also means the result itself (${task.result}, ${task.result.id}).
        if field_path and field_path[0] == 'result' and not (
                isinstance(result_data, dict) and 'result' in result_data):
            field_path = field_path[1:]

        # Navigate through field path
        current = result_data
        for field in field_path:
            if isinstance(current, dict) and field in current:
                current = current[field]
            else:
                logger.warning(f"Field {field} not found in {ref_task_id} result")
                return None

        return current

    async def _resolve_without_running(self, workflow_id: str, task_id: str, outcome: str,
                                       dependency_graph: Dict[str, List[str]]) -> None:
        """A task was skipped/blocked instead of run: give every task downstream of
        it the same final state (it can never get its inputs), so nothing waits
        forever and check_workflow_completion can account for every task.
        """
        state_key = default_sharding.get_workflow_key("state", workflow_id).encode()
        set_key = default_sharding.get_workflow_key(f"tasks:{outcome}", workflow_id).encode()
        counter = f"{outcome}_tasks".encode()
        reason_field = f"{outcome}_reason".encode()

        # The task itself (its status was recorded by the validation check)
        if await self.redis.sadd(set_key, task_id.encode()):
            await self.redis.hincrby(state_key, counter, 1)
            await self.redis.hincrby(state_key, b"pending_tasks", -1)

        resolved, frontier = {task_id}, [task_id]
        while frontier:
            upstream = frontier.pop()
            for tid, deps in dependency_graph.items():
                if upstream not in deps or tid in resolved:
                    continue
                resolved.add(tid)
                frontier.append(tid)
                if not await self.redis.sadd(set_key, tid.encode()):
                    continue  # already resolved this way
                await self.redis.hset(
                    default_sharding.get_task_key(tid, workflow_id).encode(),
                    mapping={
                        b"status": outcome.encode(),
                        reason_field: f"Upstream task {task_id} was {outcome}".encode(),
                        b"workflow_id": workflow_id.encode(),
                    })
                await self.redis.hincrby(state_key, counter, 1)
                await self.redis.hincrby(state_key, b"pending_tasks", -1)
        if len(resolved) > 1:
            logger.info(f"Task {task_id} {outcome}: {len(resolved) - 1} downstream task(s) {outcome} too")

    async def _check_validation_dependencies(
        self,
        workflow_id: str,
        task_id: str,
        dependencies: List[str]
    ) -> Optional[str]:
        """
        Check if any validation dependencies failed.
        Convention: Tasks depending on validation/v1 tasks are skipped if validation fails.

        Args:
            workflow_id: Workflow ID
            task_id: Task to check
            dependencies: List of dependency task IDs

        Returns:
            None if the task should run, otherwise the outcome already recorded
            for it: "skipped", "blocked" or "failed"
        """
        # Get workflow data to check task protocols
        workflow_data = await self.redis.hget(
            default_sharding.get_workflow_key("data", workflow_id).encode(),
            b"workflow"
        )

        if not workflow_data:
            return None

        workflow = json.loads(workflow_data)

        # Check each dependency
        for dep_id in dependencies:
            # Find the dependency task in workflow
            dep_task = self.find_task_by_id(workflow, dep_id)

            if not dep_task:
                continue

            # Check if this is a validation task (convention-based behavior)
            if dep_task.get('protocol') == 'validation/v1':
                # Get the validation task result
                task_result = await self.redis.hget(
                    default_sharding.get_task_key(dep_id, workflow_id).encode(),
                    b'result'
                )

                if task_result:
                    result_data = json.loads(task_result.decode())

                    # Check validation result
                    if not result_data.get('valid', False):
                        # Check on_failure behavior from validation result
                        on_failure = result_data.get('on_failure', 'skip')

                        if on_failure == 'skip':
                            logger.info(f"Validation {dep_id} returned valid=false, skipping {task_id}")

                            # Emit task skipped event
                            await self.event_store.store_event(
                                event_type=EventType.TASK_SKIPPED,
                                workflow_id=workflow_id,
                                task_id=task_id,
                                level=EventLevel.IMPORTANT,
                                data={
                                    'reason': f"Validation {dep_id} returned false",
                                    'validation_task': dep_id,
                                    'on_failure': on_failure
                                }
                            )

                            # Mark as skipped in status
                            await self.redis.hset(
                                default_sharding.get_task_key(task_id, workflow_id).encode(),
                                mapping={
                                    b"status": b"skipped",
                                    b"skipped_reason": f"Validation {dep_id} failed".encode(),
                                    b"skipped_at": datetime.utcnow().isoformat().encode()
                                }
                            )
                            # Also update workflow tracking
                            await self.redis.sadd(
                                default_sharding.get_workflow_key("tasks:skipped", workflow_id).encode(),
                                task_id.encode()
                            )
                            return "skipped"

                        elif on_failure == 'fail':
                            logger.info(f"Validation {dep_id} returned valid=false, failing {task_id}")
                            # Mark task as failed
                            await self.redis.hset(
                                default_sharding.get_task_key(task_id, workflow_id).encode(),
                                mapping={
                                    b"status": b"failed",
                                    b"error": f"Validation dependency {dep_id} failed".encode(),
                                    b"failed_at": datetime.utcnow().isoformat().encode()
                                }
                            )
                            # Also update workflow tracking
                            await self.redis.sadd(
                                default_sharding.get_workflow_key("tasks:failed", workflow_id).encode(),
                                task_id.encode()
                            )
                            # Emit failure event
                            await self.redis.xadd(
                                default_sharding.get_stream_key("task:failed", workflow_id).encode(),
                                {
                                    b"workflow_id": workflow_id.encode(),
                                    b"task_id": task_id.encode(),
                                    b"error": f"Validation dependency {dep_id} failed".encode(),
                                    b"error_type": b"ValidationError",  # not retried
                                    b"timestamp": datetime.utcnow().isoformat().encode()
                                }
                            )
                            return "failed"

                        elif on_failure == 'block':
                            logger.info(f"Validation {dep_id} returned valid=false, blocking {task_id}")

                            # Emit task blocked event (using CANCELLED as closest match)
                            await self.event_store.store_event(
                                event_type=EventType.TASK_CANCELLED,  # No TASK_BLOCKED yet
                                workflow_id=workflow_id,
                                task_id=task_id,
                                level=EventLevel.IMPORTANT,
                                data={
                                    'reason': f"Blocked by validation {dep_id}",
                                    'validation_task': dep_id,
                                    'on_failure': on_failure,
                                    'status': 'blocked'
                                }
                            )

                            # Mark task as blocked
                            await self.redis.hset(
                                default_sharding.get_task_key(task_id, workflow_id).encode(),
                                mapping={
                                    b"status": b"blocked",
                                    b"blocked_reason": f"Validation {dep_id} failed".encode(),
                                    b"blocked_at": datetime.utcnow().isoformat().encode()
                                }
                            )
                            # Also update workflow tracking
                            await self.redis.sadd(
                                default_sharding.get_workflow_key("tasks:blocked", workflow_id).encode(),
                                task_id.encode()
                            )
                            # Emit blocked event (similar to failed)
                            await self.redis.xadd(
                                default_sharding.get_stream_key("task:blocked", workflow_id).encode(),
                                {
                                    b"workflow_id": workflow_id.encode(),
                                    b"task_id": task_id.encode(),
                                    b"reason": f"Validation {dep_id} failed".encode(),
                                    b"timestamp": datetime.utcnow().isoformat().encode()
                                }
                            )
                            return "blocked"

                        # Check for gate control directives
                        control = result_data.get('control', {})
                        if control:
                            skip_tasks = control.get('skip_tasks', [])
                            # Find current task to get its name
                            current_task = self.find_task_by_id(workflow, task_id) or {}
                            names = {current_task.get('key'), current_task.get('name'), task_id}
                            if names & set(skip_tasks):
                                await self.redis.hset(
                                    default_sharding.get_task_key(task_id, workflow_id).encode(),
                                    mapping={
                                        b"status": b"skipped",
                                        b"skipped_reason": f"Skipped by validation gate {dep_id}".encode(),
                                        b"skipped_at": datetime.utcnow().isoformat().encode()
                                    }
                                )
                                return "skipped"

        return None

    async def handle_task_cancellation(self, workflow_id: str, data: Dict):
        """Handle task cancellation - with hard fail policy, cancel dependent tasks and workflow"""
        task_id = data.get('task_id')
        if not task_id:
            logger.error(f"Missing task_id in cancellation message")
            return

        logger.info(f"Processing task cancellation with hard fail policy: {task_id} in workflow {workflow_id}")

        # Mark task as cancelled in Redis (if not already)
        task_key = default_sharding.get_task_key(task_id, workflow_id)
        current_status = await self.redis.hget(task_key.encode(), b"status")

        if current_status and current_status.decode() in ["completed", "failed", "cancelled", "blocked"]:
            logger.info(f"Task {task_id} already in terminal state: {current_status.decode()}")
            return

        # Update task status to cancelled
        await self.redis.hset(
            task_key.encode(),
            mapping={
                b"status": b"cancelled",
                b"cancelled_at": datetime.utcnow().isoformat().encode(),
                b"cancelled_reason": data.get('reason', b'user_requested')
            }
        )

        # Add to cancelled tasks set
        await self.redis.sadd(
            default_sharding.get_workflow_key("tasks:cancelled", workflow_id).encode(),
            task_id.encode()
        )

        # Get dependency graph to find dependent tasks
        graph_key = default_sharding.get_workflow_key("dependency:graph", workflow_id)
        dependency_graph = {}

        graph_data = await self.redis.hgetall(graph_key.encode())
        for tid, deps in graph_data.items():
            dependency_graph[tid.decode()] = json.loads(deps.decode())

        # Find tasks that depend on the cancelled task
        dependent_tasks = []
        for tid, deps in dependency_graph.items():
            if task_id in deps:
                dependent_tasks.append(tid)

        # HARD FAIL POLICY: Cancel all dependent tasks (not just block them)
        for dep_task_id in dependent_tasks:
            dep_task_key = default_sharding.get_task_key(dep_task_id, workflow_id)
            dep_status = await self.redis.hget(dep_task_key.encode(), b"status")

            # Only cancel if not already in terminal state
            if not dep_status or dep_status.decode() not in ["completed", "failed", "cancelled", "blocked"]:
                logger.info(f"Cancelling dependent task {dep_task_id} due to cancelled dependency {task_id} (hard fail policy)")

                # Emit cancellation event for the dependent task (will cascade)
                await self.redis.xadd(
                    default_sharding.get_stream_key("task:cancelled", workflow_id).encode(),
                    {
                        b"task_id": dep_task_id.encode(),
                        b"workflow_id": workflow_id.encode(),
                        b"reason": f"dependency_{task_id}_cancelled".encode(),
                        b"timestamp": datetime.utcnow().isoformat().encode()
                    }
                )

        # HARD FAIL POLICY: Cancel the entire workflow when any task is cancelled
        logger.info(f"Cancelling entire workflow {workflow_id} due to task {task_id} cancellation (hard fail policy)")

        # Emit workflow cancellation event
        await self.redis.xadd(
            default_sharding.get_stream_key("workflow:cancelled", workflow_id).encode(),
            {
                b"workflow_id": workflow_id.encode(),
                b"reason": f"task_{task_id}_cancelled_hard_fail".encode(),
                b"timestamp": datetime.utcnow().isoformat().encode()
            }
        )

    async def handle_workflow_cancellation(self, workflow_id: str, data: Dict):
        """Handle workflow cancellation - cancel all non-terminal tasks"""
        logger.info(f"Processing workflow cancellation: {workflow_id}")

        # Get all tasks in the workflow
        tasks_key = default_sharding.get_workflow_key("tasks", workflow_id)
        task_ids = await self.redis.smembers(tasks_key.encode())

        if not task_ids:
            # Get tasks from workflow data if not in tasks set
            workflow_data = await self.redis.hget(
                default_sharding.get_workflow_key("data", workflow_id).encode(),
                b"workflow"
            )
            if workflow_data:
                workflow = json.loads(workflow_data.decode())
                task_ids = [task['id'].encode() for task in workflow.get('tasks', [])]

        cancelled_count = 0
        for task_id_bytes in task_ids:
            task_id = task_id_bytes.decode() if isinstance(task_id_bytes, bytes) else task_id_bytes
            task_key = default_sharding.get_task_key(task_id, workflow_id)

            # Check current status
            current_status = await self.redis.hget(task_key.encode(), b"status")

            # Only cancel non-terminal tasks
            if not current_status or current_status.decode() not in ["completed", "failed", "cancelled", "blocked"]:
                # Emit task cancellation event for each task
                await self.redis.xadd(
                    default_sharding.get_stream_key("task:cancelled", workflow_id).encode(),
                    {
                        b"task_id": task_id.encode(),
                        b"workflow_id": workflow_id.encode(),
                        b"reason": b"workflow_cancelled",
                        b"timestamp": datetime.utcnow().isoformat().encode()
                    }
                )
                cancelled_count += 1

        logger.info(f"Emitted cancellation for {cancelled_count} tasks in workflow {workflow_id}")

        # Update workflow status
        await self.redis.hset(
            default_sharding.get_workflow_key("status", workflow_id).encode(),
            mapping={
                b"status": b"cancelled",
                b"cancelled_at": datetime.utcnow().isoformat().encode(),
                b"cancelled_reason": data.get('reason', b'user_requested')
            }
        )

        # Store cancellation event
        await self.event_store.store_event(
            event_type=EventType.WORKFLOW_CANCELLED,
            workflow_id=workflow_id,
            level=EventLevel.CRITICAL,
            data={
                'reason': data.get('reason', 'user_requested'),
                'tasks_cancelled': cancelled_count
            }
        )
