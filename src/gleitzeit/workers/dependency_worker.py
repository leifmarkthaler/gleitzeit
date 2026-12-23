"""
Dependency resolution worker Gleitzeit

Resolves task dependencies within workflow shards for maximum locality.
"""

import time
import asyncio
import random
import json
import logging
import re
from typing import Dict, Any, List, Set, Optional, Tuple
from datetime import datetime

from .base import BaseWorker, WorkerConfig
from ..core.sharding import default_sharding
from ..core import handler_defaults
from ..core.archive import mark_finished, publish_resume
from ..core.blobs import contains_ref, copy_blobs, materialize, store_value
from ..core.replay import plan_key
from ..core import required_reuse
from ..core import replay as replay_rules
from ..core.resolution import _Missing, _NOT_A_REFERENCE, _resolve_reference, resolve_task_parameters
from ..core.statuses import TASK_FINAL
from ..core import commits, joins, loops, mapping, run_graph, run_progress
from ..core import files as run_files
from ..core.workflow_state import (TERMINAL_WORKFLOW_STATUSES, get_workflow_status,
                                   is_workflow_finished)
from ..core.cache import LRUCache
from ..core.worker_registry import is_alive
from ..core.events import EventType
from ..core.event_store import EventStore, EventLevel

logger = logging.getLogger(__name__)

# KEYS: tasks:completed, the run's state hash. ARGV: task id, its dispatch counter,
# the terminal run statuses. 1: counted now; 0: counted before.
# This process - a restarted worker keeps its worker id, not this.
_BOOT = __import__("uuid").uuid4().hex

# A once-guard and who holds it while the work runs (dependency_worker._once).
# KEYS: the guard set, its holders hash. ARGV: member, holder. 1: taken.
_GUARD_TAKE = """
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('HSET', KEYS[2], ARGV[1], ARGV[2])
return 1
"""
# Take a guard over from a holder known to be dead - only if it still holds it.
# KEYS: holders hash. ARGV: member, the dead holder, the new holder. 1: taken over.
_GUARD_TAKE_OVER = """
if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
return 1
"""

# KEYS: the run's state hash. ARGV: its initial field/value pairs (with
# initialized_at). 1: written; 0: written before (a redelivered submission).
_INIT_STATE = """
if redis.call('HEXISTS', KEYS[1], 'initialized_at') == 1 then return 0 end
redis.call('HSET', KEYS[1], unpack(ARGV))
return 1
"""

# KEYS: tasks:running (the claims), the run's state hash, the run's task:ready
# stream. ARGV: task id, the counter to increment ('' none), '1' to take it from
# pending_tasks, then the ready message's field/value pairs (none: claim only).
# 1: claimed (and sent); 0: another caller claimed it first; 2: the run is
# paused (core/pause.py) - not claimed, it stays pending until the resume.
_CLAIM_AND_SEND = """
if redis.call('HEXISTS', KEYS[2], 'paused_at') == 1 then return 2 end
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
if ARGV[2] ~= '' then redis.call('HINCRBY', KEYS[2], ARGV[2], 1) end
if ARGV[3] == '1' then redis.call('HINCRBY', KEYS[2], 'pending_tasks', -1) end
if #ARGV > 3 then redis.call('XADD', KEYS[3], '*', unpack(ARGV, 4)) end
return 1
"""

# the run statuses a map's or loop's own instances may be committed in: those tasks may be added
# in (core/commits.py), and paused - a pause stops starts, the instances wait for the resume
EXPANDABLE_STATUSES = commits.ADDABLE_STATUSES + ("paused",)

# A replay's required reuse that cannot be held: the task is claimed, counted like a send and failed
# in one step - it never reaches task:ready (core/required_reuse.py).
# KEYS: tasks:running, state hash, the task's state hash, tasks:failed, task:permanently_failed.
# ARGV: task id, its dispatch counter ('' none), '1' to take it from pending_tasks, n, n task
# field/value pairs, then the failure message's pairs. 1: refused; 0: another caller claimed it
# first; 2: the run is paused - nothing done, the resume decides again.
_CLAIM_AND_REFUSE = """
if redis.call('HEXISTS', KEYS[2], 'paused_at') == 1 then return 2 end
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
if ARGV[2] ~= '' then redis.call('HINCRBY', KEYS[2], ARGV[2], 1) end
if ARGV[3] == '1' then redis.call('HINCRBY', KEYS[2], 'pending_tasks', -1) end
local n = tonumber(ARGV[4])
redis.call('HSET', KEYS[3], unpack(ARGV, 5, 4 + 2 * n))
redis.call('SADD', KEYS[4], ARGV[1])
redis.call('XADD', KEYS[5], '*', unpack(ARGV, 5 + 2 * n))
return 1
"""

# A replay's reused task: claimed, counted and completed in one step.
# KEYS: tasks:running, state hash, the task's state hash, task:completed stream.
# ARGV: task id, its dispatch counter, n, n task field/value pairs, then the
# completion message's pairs. 1: done; 0: another caller claimed it first;
# 2: the run is paused - nothing done.
_CLAIM_AND_REUSE = """
if redis.call('HEXISTS', KEYS[2], 'paused_at') == 1 then return 2 end
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('HINCRBY', KEYS[2], ARGV[2], 1)
redis.call('HINCRBY', KEYS[2], 'pending_tasks', -1)
local n = tonumber(ARGV[3])
redis.call('HSET', KEYS[3], unpack(ARGV, 4, 3 + 2 * n))
redis.call('XADD', KEYS[4], '*', unpack(ARGV, 4 + 2 * n))
return 1
"""

# -1: the run is gone (deleted or archived): nothing is counted - incrementing
# would make its state again, a run that looked live with only counters in it
# -2: counted as cancelled already - the cancel stands; checked here, in one step
# with counting: checked before in its own round trip, a cancel counted in
# between left the task in both sets - counted twice, the run finished while a
# task still ran (audit 0.5.6, C2). KEYS[3]: tasks:cancelled.
_COUNT_COMPLETION = """
if redis.call('EXISTS', KEYS[2]) == 0 then return -1 end
if redis.call('SISMEMBER', KEYS[3], ARGV[1]) == 1 then return -2 end
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('HINCRBY', KEYS[2], 'completed_tasks', 1)
local status = redis.call('HGET', KEYS[2], 'status')
for i = 3, #ARGV do
    if status == ARGV[i] then return 1 end
end
redis.call('HINCRBY', KEYS[2], ARGV[2], -1)
return 1
"""


# A task's cancel, decided and counted in one step (audit 0.5.6, C2, C3).
# KEYS: tasks:cancelled, the task's state, the run's state, tasks:running,
# tasks:failure_counted, then one outcome set per ARGV[7..] name.
# ARGV: task id, reason, now, run id, the dispatch counter, final run statuses (comma).
# Returns "was:<outcome>" - it finished before (keeps that outcome); "again" -
# counted before (a redelivery: what follows is done again, it is idempotent);
# "finished" - the run had ended (marked only); "counted".
# The check against the outcome sets used to be its own round trip (a completion
# counted in between: both), and "processed" was marked before the counters
# (a crash in between: never counted, the run hung).
_CANCEL = """
local task = ARGV[1]
for i = 7, #ARGV do
    if redis.call('SISMEMBER', KEYS[i - 1], task) == 1 then
        -- a failure not processed yet: the cancel wins (see handle_task_failure)
        if not (ARGV[i] == 'failed' and redis.call('SISMEMBER', KEYS[5], task) == 0) then
            redis.call('HSET', KEYS[2], 'status', ARGV[i])
            return 'was:' .. ARGV[i]
        end
    end
end
redis.call('HSET', KEYS[2], 'status', 'cancelled', 'workflow_id', ARGV[4])
redis.call('HSETNX', KEYS[2], 'cancelled_reason', ARGV[2])
redis.call('HSETNX', KEYS[2], 'cancelled_at', ARGV[3])
if redis.call('SADD', KEYS[1], task) == 0 then return 'again' end
local status = redis.call('HGET', KEYS[3], 'status') or ''
for s in string.gmatch(ARGV[6], '[^,]+') do if s == status then return 'finished' end end
redis.call('HINCRBY', KEYS[3], 'cancelled_tasks', 1)
if redis.call('SISMEMBER', KEYS[4], task) == 1 then
    redis.call('HINCRBY', KEYS[3], ARGV[5], -1)
else
    redis.call('HINCRBY', KEYS[3], 'pending_tasks', -1)
end
return 'counted'
"""


# A task's permanent failure, decided and counted in one step (audit 0.5.6, C3).
# KEYS: tasks:cancelled, tasks:failure_counted, the run's state, tasks:failed,
# the task's state, tasks:completed. ARGV: task id, the dispatch counter, final
# run statuses (comma).
# -3: it completed (it ran twice, the other run finished) - the completion
# stands (audit 0.5.6, E3); -2: cancelled meanwhile - the cancel stands; 0: counted before (a redelivery:
# what follows is done again); 1: counted. "Counted" used to be marked before
# the counters and the run's failure: a crash in between - the redelivery was
# skipped as a duplicate, the run hung until the stall rule failed it.
_COUNT_FAILURE = """
local task = ARGV[1]
if redis.call('SISMEMBER', KEYS[6], task) == 1 then
    redis.call('SREM', KEYS[4], task)
    return -3
end
if redis.call('SISMEMBER', KEYS[1], task) == 1 then
    redis.call('SREM', KEYS[4], task)
    redis.call('HSET', KEYS[5], 'status', 'cancelled')
    return -2
end
if redis.call('HGET', KEYS[5], 'status') ~= 'failed' then return -4 end
if redis.call('SADD', KEYS[2], task) == 0 then return 0 end
redis.call('HINCRBY', KEYS[3], 'failed_tasks', 1)
local status = redis.call('HGET', KEYS[3], 'status') or ''
local active = true
for s in string.gmatch(ARGV[3], '[^,]+') do if s == status then active = false end end
if active then redis.call('HINCRBY', KEYS[3], ARGV[2], -1) end
redis.call('SADD', KEYS[4], task)
return 1
"""

# A task resolved without running (skipped / blocked), recorded once with its
# counters in one step (audit 0.5.6, C3 - marked first, a crash before the
# counters left them wrong for good). KEYS: tasks:<outcome>, the task's state,
# the run's state. ARGV: task id, outcome, reason ("" - its status is recorded
# already), run id, the counter it leaves. 1: recorded; 0: it was already.
_RESOLVE = """
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
if ARGV[3] ~= '' then
    redis.call('HSET', KEYS[2], 'status', ARGV[2], ARGV[2] .. '_reason', ARGV[3], 'workflow_id', ARGV[4])
end
redis.call('HINCRBY', KEYS[3], ARGV[2] .. '_tasks', 1)
redis.call('HINCRBY', KEYS[3], ARGV[5], -1)
return 1
"""

# Write a run's state only while it has not ended (KEYS: state; ARGV: final
# statuses (comma), then field/value pairs): a cancel or another final status
# written since it was read is not overwritten (audit 0.5.6, C4). 1: written.
_SET_IF_ACTIVE = """
local status = redis.call('HGET', KEYS[1], 'status') or ''
for s in string.gmatch(ARGV[1], '[^,]+') do if s == status then return 0 end end
redis.call('HSET', KEYS[1], unpack(ARGV, 2))
return 1
"""


# A run's in-progress status, changed only if it is still the one it was read
# as and the run is not paused - a cancel (or any final status) written in
# between used to be overwritten: a cancelled run became "waiting" again.
# KEYS: state, the old status index, the new one. ARGV: expected, new, run id, score.
_TRANSITION = """
if redis.call('HGET', KEYS[1], 'status') ~= ARGV[1] then return 0 end
if redis.call('HEXISTS', KEYS[1], 'paused_at') == 1 then return 0 end
redis.call('HSET', KEYS[1], 'status', ARGV[2])
redis.call('ZREM', KEYS[2], ARGV[3])
redis.call('ZADD', KEYS[3], ARGV[4], ARGV[3])
return 1
"""


def _is_collector(task) -> bool:
    """A map or loop task: expanded by this worker, never sent to a worker."""
    return mapping.is_map(task) or loops.is_loop(task)


# Set a run's final status only if total_tasks is unchanged and it is not
# finished already (KEYS: state; ARGV: status, expected total, final statuses)
_FINISH_LUA = """
if (redis.call('HGET', KEYS[1], 'total_tasks') or '0') ~= ARGV[2] then return 0 end
local status = redis.call('HGET', KEYS[1], 'status') or ''
for s in string.gmatch(ARGV[3], '[^,]+') do if s == status then return 0 end end
redis.call('HSET', KEYS[1], 'status', ARGV[1])
return 1
"""


# The handlers that read `params.inputs` - the dependencies' results the
# resolution adds to every task. For the others they are carried along unused:
# a changed upstream result is no changed input for a shell or HTTP task.
# one definition of "the same input" - diff, replay check, instances (core/fingerprint.py)
from ..core.fingerprint import same_input as _same_input  # noqa: E402


def _provenance(original: str, source_id: str, source_origin) -> Dict[bytes, bytes]:
    """Where a reused result comes from: `reused_from` - the run and task that
    produced it (followed through replays of replays: the original may have
    reused it itself) - and `reused_via` - the run it was taken from, when
    that is another one (docs/decisions/replay.md)."""
    via = f"{original}/{source_id}"
    origin = source_origin.decode() if isinstance(source_origin, bytes) else source_origin
    if origin and origin != via:
        return {b"reused_from": origin.encode(), b"reused_via": via.encode()}
    return {b"reused_from": via.encode()}


class DependencyWorker(BaseWorker):
    """
    Worker that resolves task dependencies after completions.

    It holds a replay's required reuse (core/required_reuse.py) - advertised in its registry entry.

    Features:
    - Processes task:completed events
    - Resolves dependencies within same shard
    - Emits ready tasks to same shard
    - Maintains dependency graphs in Redis
    """
    COMMIT_ATTEMPTS = 100      # a commit on a moved HEAD is tried again (many maps expanding at once)
    FEATURES = (required_reuse.FEATURE,)


    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        # Use LRU cache for dependency caching
        cache_size = config.__dict__.get('dependency_cache_size', 500)
        cache_ttl = config.__dict__.get('dependency_cache_ttl', 1800)  # 30 minutes default
        self.dependency_cache = LRUCache(max_size=cache_size, default_ttl=cache_ttl)
        self._archived_originals = LRUCache(max_size=20, default_ttl=3600)   # replays of archived runs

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
                "task:cancelled", "workflow:cancelled", "workflow:resume", "workflow:tasks_added"]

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
            elif "workflow:tasks_added" in stream:
                await self.handle_tasks_added(workflow_id, data)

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

        # Ended before it started (cancelled while being validated - a validation
        # failure then carries no definition), or a message without one: never
        # started - it would store a `null` definition for a run with no tasks
        if workflow_status in TERMINAL_WORKFLOW_STATUSES or not data.get('workflow'):
            logger.info(f"Workflow {workflow_id} not started: "
                        f"{workflow_status or 'no definition in the message'}")
            return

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

        # Store the dependency index (derived from the definition - core/run_graph.py)
        await run_graph.write_dependency_index(self.redis, workflow_id, dependency_graph)

        # A replay reuses results of the original run (see core/replay.py)
        reused, replay_plan = await self._apply_replay_plan(workflow_id, workflow_data)

        # Find and emit initial tasks: no dependencies - or, in a replay, only
        # reused ones (their parameters may reference the reused results)
        if reused:
            initial_tasks = [
                await self.resolve_task_parameters(dict(t), workflow_id)
                for t in workflow_data.get('tasks', [])
                if t['id'] not in reused and self._dependencies_met(dependency_graph.get(t['id'], []), reused)
            ]
        else:
            # resolved as well: no references (validation), but `$${...}` escapes
            initial_tasks = [await self.resolve_task_parameters(dict(t), workflow_id)
                             for t in self.find_initial_tasks(dependency_graph, workflow_data)]
        shard = default_sharding.get_shard(workflow_id)
        # a map ready at the start (a literal list, or its dependencies reused)
        # is expanded below - it never goes to a worker
        initial_maps = [t['id'] for t in initial_tasks if _is_collector(t)]
        initial_tasks = [t for t in initial_tasks if not _is_collector(t)]
        # a replay's protected tasks are decided once the run's state exists (below): reused or
        # refused with their counters - they stay pending until then (core/required_reuse.py)
        required, problem = await self._required_reuse(workflow_id)
        protected = list(initial_tasks) if problem else \
            [t for t in initial_tasks if (t.get("key") or t.get("name")) in required]
        initial_tasks = [t for t in initial_tasks if t not in protected]

        # Store consolidated workflow state (replaces both workflow:state and workflow:status).
        # It is written BEFORE the first tasks are sent: a run never has a task on task:ready
        # while it still reads `loaded`, so a pause or added tasks are accepted from the moment
        # a task can run. The first tasks count as pending here; each one moves to its in-flight
        # counter when it is claimed and sent (below), as every later task does.
        pending_count = len(workflow_data.get('tasks', [])) - len(reused)
        now = datetime.utcnow().isoformat()

        # Get workflow metadata
        workflow_name = workflow_data.get('name', 'unnamed')
        workflow_description = workflow_data.get('description', '')
        workflow_version = workflow_data.get('version', '1.0.0')

        # The run's first status, from the in-flight counters its first tasks will
        # take - by the shared rule (core/run_progress.py; signal/send counted as
        # waiting before). The counters themselves start at 0: each send counts.
        counters = [run_progress.dispatch_counter(t) for t in initial_tasks]
        running_count = counters.count(b"running_tasks")
        waiting_count = counters.count(b"waiting_tasks")
        initial_status = (b"running" if running_count or not initial_tasks
                          else b"waiting" if waiting_count else b"scheduled")

        # The run's state - written once. A redelivered workflow:submitted (the
        # DependencyWorker died while handling it) used to write it again from
        # the definition: total_tasks back to the definition's count after a
        # map had added its instances, completed_tasks back to 0 - the run then
        # "completed" after a few completions, its map still mapping, the tasks
        # after it never run. Everything else below may run again (sending a
        # task claims it; expanding a map is guarded).
        initial_state = {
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
                b"waiting_tasks": b"0",
                b"scheduled_tasks": b"0",
                b"pending_tasks": str(pending_count).encode(),
                b"running_tasks": b"0",

                # Worker tracking
                b"worker_id": self.config.worker_id.encode()
            }
        initial_state[b"initialized_at"] = now.encode()
        first_time = await self.redis.eval(
            _INIT_STATE, 1, default_sharding.get_workflow_key("state", workflow_id).encode(),
            *[x for kv in initial_state.items() for x in kv])
        if not first_time:
            logger.info(f"Workflow {workflow_id}: submission delivered again - state kept, sending what was not sent")
            if await is_workflow_finished(self.redis, workflow_id):
                return

        if replay_plan and first_time:
            await self.redis.hset(default_sharding.get_workflow_key("state", workflow_id).encode(), mapping={
                b"replay_of": replay_plan[b"replay_of"],
                b"replay_from_task": replay_plan.get(b"from_task", b""),
                b"replay_of_task": replay_plan.get(b"replay_of_task", b""),
                b"replay_definition_changed": replay_plan.get(b"definition_changed", b"0"),
                b"replay_from_version": replay_plan.get(b"from_version", b"0"),
                b"reused_tasks": str(len(reused)).encode(),
            })

        # Add workflow to appropriate status index for reconciliation worker
        shard = default_sharding.get_shard(workflow_id)
        if first_time:
            status_str = initial_status.decode()
            status_index_key = f"{{shard:{shard}}}:workflows:by_status:{status_str}"
            await self.redis.zadd(
                status_index_key.encode(),
                {workflow_id.encode(): time.time()}
            )

        for task_data in initial_tasks:
            # Recorded as dispatched (a failure elsewhere must not mark an
            # executing initial task as blocked), counted (from pending to its
            # in-flight counter) and sent, in one Lua script; a redelivered
            # submission sends only what was not sent yet. A run paused since its
            # state was written keeps the task pending: the resume sends it, with
            # the same counter.
            if not await self._send(workflow_id, task_data['id'], task_data,
                                    counter=run_progress.dispatch_counter(task_data), from_pending=True):
                continue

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

            logger.info(f"Emitted initial task {task_data['id']} to shard {shard}")

        # Log INFO: Initial tasks emitted
        await self.log_worker_info(
            "initial_tasks_emitted",
            f"Emitted {len(initial_tasks)} initial tasks for workflow {workflow_id}",
            workflow_id=workflow_id,
            initial_task_count=len(initial_tasks),
            total_task_count=len(workflow_data.get('tasks', []))
        )

        for task_data in protected:
            await self._send(workflow_id, task_data['id'], task_data,
                             counter=run_progress.dispatch_counter(task_data), from_pending=True)
        if protected:
            await self.check_workflow_completion(workflow_id)

        if initial_maps:
            graph = await run_graph.load(self.redis, workflow_id)
            for collector in initial_maps:
                ready, resolved = await self._expand(workflow_id, graph, collector)
                for task_id in resolved:
                    ready += await self._evaluate_dependents(workflow_id, task_id)
                await self._dispatch(workflow_id, ready, triggered_by=collector)
            await self.check_workflow_completion(workflow_id)
        elif reused and not initial_tasks:
            await self.check_workflow_completion(workflow_id)   # everything reused
        if not first_time:
            await self._release_ready(workflow_id, "submission delivered again")
            await self.check_workflow_completion(workflow_id)

    async def _apply_replay_plan(self, workflow_id: str, workflow_data: Dict):
        """Mark the tasks a replay reuses as completed, with the original's results.

        Returns (ids of reused tasks, the plan hash or {} for a normal run).
        """
        replay_plan = await self.redis.hgetall(plan_key(workflow_id))
        if not replay_plan:
            return set(), {}
        original = replay_plan[b"replay_of"].decode()
        reuse = json.loads(replay_plan.get(b"reuse", b"{}"))      # key -> original task id
        check = set(json.loads(replay_plan.get(b"check", b"[]")))
        # results carried by the plan (the original run is in the archive)
        carried = json.loads(replay_plan.get(b"reuse_results", b"{}"))
        carried_origins = json.loads(replay_plan.get(b"reuse_origins", b"{}"))
        tasks = workflow_data.get('tasks', [])
        by_key = {t.get('key', t['id']): t['id'] for t in tasks}
        key_of = {t['id']: t.get('key', t['id']) for t in tasks}
        children: Dict[str, List[str]] = {}
        for t in tasks:
            for d in t.get('dependencies', []):
                children.setdefault(key_of.get(d, d), []).append(t.get('key', t['id']))

        # first the evidence: the original's result and what it refers to (blobs,
        # files) must be readable - a missing blob never becomes a completed task
        found, without = {}, {}
        for key, source_task_id in reuse.items():
            task_id = by_key.get(key)
            if not task_id:
                continue
            result, source_files, source_inputs, source_origin, source_defaults = await self.redis.hmget(
                default_sharding.get_task_key(source_task_id, original).encode(),
                b"result", b"files", b"input_files", b"reused_from", handler_defaults.FIELD)
            if result is None and key in carried:
                result = json.dumps(carried[key]).encode()
                source_origin = carried_origins.get(key, "").encode() or None
            if result is None:
                without[key] = "the original's result is gone"
                continue
            try:
                value = json.loads(result)
            except ValueError:
                value = None
            why = await replay_rules.missing_evidence(self.redis, value, source_files)
            if why:
                without[key] = why
                continue
            found[key] = (task_id, source_task_id, result, value, source_files, source_inputs, source_origin,
                          source_defaults)
        if without:
            # they and what reuses below them are decided by input instead (and run: no evidence)
            moved, stack = set(), list(without)
            while stack:
                k = stack.pop()
                if k not in moved:
                    moved.add(k)
                    stack.extend(children.get(k, []))
            moved &= set(reuse)
            for k in moved:
                found.pop(k, None)
            check |= moved
            await self.redis.hset(plan_key(workflow_id), mapping={
                b"check": json.dumps(sorted(check)).encode(), b"evidence_missing": json.dumps(without).encode()})
            logger.warning(f"Replay {workflow_id}: not reused for lack of evidence: {without}")

        reused = set()
        now = datetime.utcnow().isoformat().encode()
        for key, (task_id, source_task_id, result, value, source_files, source_inputs, source_origin,
                  source_defaults) in found.items():
            # large results: copy the blobs into this run (it must not depend on
            # the original staying in Redis)
            if value is not None and contains_ref(value):
                result = json.dumps(await copy_blobs(self.redis, value, workflow_id)).encode()
            await self.redis.hset(default_sharding.get_task_key(task_id, workflow_id).encode(), mapping={
                b"status": b"completed",
                b"result": result,
                b"completed_at": now,
                **_provenance(original, source_task_id, source_origin),
                b"replay_decision": b"reused",
                b"workflow_id": workflow_id.encode(),
                # its files too - records by hash, the contents are shared (core/files.py)
                **({b"files": source_files} if source_files else {}),
                **({b"input_files": source_inputs} if source_inputs else {}),
                # what it ran with - a replay of this run compares it (core/handler_defaults.py)
                **({handler_defaults.FIELD: source_defaults} if source_defaults is not None else {}),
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

        # Count the completion once - the guard and the counters in one Lua
        # script: separate commands left a counted completion whose counters,
        # or whose dependents, a crash or an exception in between never
        # updated - and the redelivered message was skipped as a duplicate:
        # the dependents never started, the run failed as a zombie.
        counter = run_progress.dispatch_counter(await run_graph.task(self.redis, workflow_id, task_id))
        first = await self.redis.eval(
            _COUNT_COMPLETION, 3,
            default_sharding.get_workflow_key("tasks:completed", workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            default_sharding.get_workflow_key("tasks:cancelled", workflow_id).encode(),
            task_id.encode(), counter, *[s.encode() for s in TERMINAL_WORKFLOW_STATUSES])
        if first == -2:
            # cancelled while its completion was on the way: the cancel was
            # counted first and stands (see handle_task_cancellation)
            logger.info(f"Task {task_id} completed after it was cancelled - stays cancelled")
            return
        if first == -1:
            logger.info(f"Task {task_id} completed for {workflow_id}, which is gone (deleted or archived) - ignored")
            return
        if not first:
            # counted before - but its dependents may not have been released
            # (handled again below: deciding a dependent is idempotent - one
            # already decided or claimed is skipped)
            logger.debug(f"Task {task_id} already counted - releasing its dependents again")

        # A finished workflow (e.g. failed because another branch failed for good)
        # must not start new tasks or have its final status recomputed.
        if await is_workflow_finished(self.redis, workflow_id):
            logger.info(f"Task {task_id} completed after workflow {workflow_id} finished - not dispatching dependents")
            return

        # The run's dependencies (the index; core/run_graph.py)
        dependency_graph = await run_graph.dependency_map(self.redis, workflow_id)
        if not dependency_graph:
            logger.warning(f"No dependency graph found for workflow {workflow_id}")
            return

        # Its dependents: each one's join rule decides (core/joins.py)
        ready_tasks = await self._evaluate_dependents(workflow_id, task_id)
        if ready_tasks:
            await self.log_worker_debug(          # task:ready events record each of them
                "dependencies_resolved",
                f"Resolved {len(ready_tasks)} newly ready tasks after {task_id} completion",
                workflow_id=workflow_id,
                task_id=task_id,
                sample_rate=1.0,
                ready_task_count=len(ready_tasks)
            )
        await self._dispatch(workflow_id, ready_tasks, triggered_by=task_id)
        if not first:
            await self._release_ready(workflow_id, f"completion of {task_id} delivered again")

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

        # A failure announced before the run was retried, handled after it: the
        # task is pending or running again - this failure is over. Counted, it
        # failed the retried run at once (found 2026-12-11; checked again
        # atomically in _COUNT_FAILURE: -4)
        status = await self.redis.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
        if status not in (b"failed", b"cancelled"):
            logger.info(f"Failure of {task_id} is stale - the task is "
                        f"{(status or b'gone').decode()} again (retried) - not counted")
            return

        # Absorbed (a join rule or optional: true) - recorded before the failure
        # counts anywhere: a completion checked in between saw a failure nothing
        # absorbed and ended the run "failed" (messages are handled concurrently)
        # (not for a task cancelled already - _COUNT_FAILURE below decides that in
        # one step, this check only spares the mark)
        state_key = default_sharding.get_workflow_key("state", workflow_id).encode()
        run_status = (await self.redis.hget(state_key, b"status") or b"unknown").decode()
        cancelled = await self.redis.sismember(
            default_sharding.get_workflow_key("tasks:cancelled", workflow_id).encode(), task_id.encode())
        absorbed = (not cancelled and run_status not in TERMINAL_WORKFLOW_STATUSES
                    and await self._absorbed(workflow_id, task_id))
        if absorbed:
            await self.redis.sadd(default_sharding.get_workflow_key(run_progress.ABSORBED, workflow_id).encode(),
                                  task_id.encode())

        # Count each failure once, in one step with its counters (_COUNT_FAILURE):
        # a redelivered task:permanently_failed message (at-least-once streams)
        # used to count it again; and marked before the counters, a crash in
        # between was never counted. tasks:failed cannot be the guard - the
        # RetryWorker adds the task there before emitting; resume removes it.
        counted = await self.redis.eval(
            _COUNT_FAILURE, 6,
            default_sharding.get_workflow_key("tasks:cancelled", workflow_id).encode(),
            default_sharding.get_workflow_key("tasks:failure_counted", workflow_id).encode(),
            state_key,
            default_sharding.get_workflow_key("tasks:failed", workflow_id).encode(),
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            default_sharding.get_workflow_key("tasks:completed", workflow_id).encode(),
            task_id.encode(), run_progress.dispatch_counter(await run_graph.task(self.redis, workflow_id, task_id)),
            ",".join(sorted(TERMINAL_WORKFLOW_STATUSES)).encode())
        if counted == -3:
            logger.info(f"Task {task_id} failed after it completed - its completion stands")
            return
        if counted == -4:
            logger.info(f"Failure of {task_id} is stale - the task was retried meanwhile - not counted")
            return
        if counted == -2:
            # cancelled meanwhile: the cancel stands (the RetryWorker added it to tasks:failed)
            logger.info(f"Task {task_id} failed after it was cancelled - stays cancelled")
            return
        if counted == 0:
            logger.debug(f"Failure of {task_id} counted before - deciding what follows again")

        # HARD FAIL POLICY: Immediately fail the workflow on first task failure
        # Get current workflow status
        workflow_state = await self.redis.hgetall(
            default_sharding.get_workflow_key("state", workflow_id).encode()
        )
        current_status = workflow_state.get(b"status", b"unknown").decode()

        # Absorbed: every dependent tolerates failures (a join rule other than
        # all_succeeded), or it has none and is optional - the run continues
        if current_status not in TERMINAL_WORKFLOW_STATUSES and absorbed:
            logger.info(f"Task {task_id} failed - absorbed by join rules, workflow {workflow_id} continues")
            ready = await self._evaluate_dependents(workflow_id, task_id)
            await self._dispatch(workflow_id, ready, triggered_by=task_id)
            await self.check_workflow_completion(workflow_id)
            await self.check_workflow_status_transition(workflow_id)
            return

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

            # The run fails now - unless it ended meanwhile (a cancel written
            # since its status was read stands: audit 0.5.6, C4)
            fields = {b"status": b"failed", b"completed_at": datetime.utcnow().isoformat().encode(),
                      b"blocked_tasks": str(blocked_count).encode(), b"pending_tasks": b"0",
                      b"running_tasks": b"0", b"scheduled_tasks": b"0", b"waiting_tasks": b"0"}
            if not await self.redis.eval(
                    _SET_IF_ACTIVE, 1, default_sharding.get_workflow_key("state", workflow_id).encode(),
                    ",".join(sorted(TERMINAL_WORKFLOW_STATUSES)).encode(),
                    *[x for kv in fields.items() for x in kv]):
                logger.info(f"Workflow {workflow_id} ended meanwhile - not marked failed")
                return
            await mark_finished(self.redis, workflow_id)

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
        all_tasks = set(await run_graph.dependency_map(self.redis, workflow_id))

        def members(name):
            return default_sharding.get_workflow_key(name, workflow_id).encode()

        done = {t.decode() for t in await self.redis.smembers(members("tasks:completed"))}
        done |= {t.decode() for t in await self.redis.smembers(members("tasks:failed"))}
        dispatched = {t.decode() for t in await self.redis.smembers(members("tasks:running"))}

        blocked = []
        failed_name = (await run_graph.task(self.redis, workflow_id, failed_task_id) or {}).get("key") or failed_task_id
        reason = f"Workflow failed: task {failed_name} failed permanently".encode()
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
        if data.get("kind") == "unpause":
            # resumed after a pause (core/pause.py): send what became ready meanwhile
            await self._release_ready(workflow_id, "resumed after a pause")
            await self.check_workflow_status_transition(workflow_id)
            await self.check_workflow_completion(workflow_id)
            return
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

        graph = await run_graph.dependency_map(self.redis, workflow_id)
        blocked = members(await self.redis.smembers(key("tasks:blocked")))

        # Everything downstream of a task that stays failed can still never run -
        # unless its join rule tolerates that (a merge, a quorum)
        run_def = await run_graph.load(self.redis, workflow_id)
        doomed = failed - retry
        changed = True
        while changed:
            changed = False
            for tid, deps in graph.items():
                if tid in doomed or not doomed.intersection(deps):
                    continue
                join = (run_def.task(tid) or {}).get("join") if run_def else None
                if joins.evaluate(join, {d: joins.FAILED if d in doomed else joins.OPEN for d in deps}) == joins.BLOCK:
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
            await self.redis.srem(key("tasks:failure_counted"), *retry)   # their next failure counts again
            await self.redis.srem(key(run_progress.ABSORBED), *retry)
        if unblock:
            await self.redis.srem(key("tasks:blocked"), *unblock)
        await self.redis.srem(key("tasks:running"), *(retry | unblock))  # so they can be claimed again

        # the finish undone and the run published running, in one step (archive.publish_resume):
        # a concurrent archiver never sees the earlier finish undone while the status still shows it
        published = await publish_resume(self.redis, workflow_id, {
            b"status": b"running",
            b"failed_tasks": str(len(failed - retry)).encode(),
            b"blocked_tasks": str(len(blocked - unblock)).encode(),
        })
        if not published:                    # its state is gone (archived or deleted meanwhile)
            logger.warning(f"Not resuming {workflow_id}: its state is gone")
            return
        shard = default_sharding.get_shard(workflow_id)
        await self.redis.zrem(f"{{shard:{shard}}}:workflows:by_status:failed".encode(), workflow_id.encode())
        await self.redis.zadd(f"{{shard:{shard}}}:workflows:by_status:running".encode(),
                              {workflow_id.encode(): time.time()})

        # Dispatch what can run now; the rest follows when its dependencies complete
        run = await run_graph.load(self.redis, workflow_id)
        outcomes = await self._task_outcomes(workflow_id)
        dispatched = []
        for tid in sorted(retry | unblock):
            deps = graph.get(tid, [])
            join = (run.task(tid) or {}).get("join") if run else None
            if joins.evaluate(join, {d: outcomes.get(d, joins.OPEN) for d in deps}) != joins.READY:
                continue
            # the validation check too: it used to be skipped here, so a resume
            # ran a task that a validation had stopped
            if not await self._admit(workflow_id, tid, graph.get(tid, []), graph):
                continue
            task_def = run.task(tid) if run else None
            if not task_def:
                continue
            resolved = await self.resolve_task_parameters(task_def.copy(), workflow_id)
            if await self._send(workflow_id, tid, resolved, counter=run_progress.dispatch_counter(task_def)):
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

    # ---------------------------------------------------------------- readiness
    # One rule and one admission for every dispatch path (after a completion,
    # resume, the start of a run/replay). Join rules will extend the rule here.

    @staticmethod
    def _dependencies_met(dependencies, completed) -> bool:
        """The readiness rule: every dependency completed."""
        return all(dep in completed for dep in dependencies)

    # ---------------------------------------------------------------- join rules

    async def _absorbed(self, workflow_id: str, task_id: str) -> bool:
        graph = await run_graph.load(self.redis, workflow_id)
        if not graph:
            return False
        if self._inside_tolerant_item(graph, task_id):
            return True                     # the map tolerates a failed item: it stays in the item
        dependents = graph.dependents(task_id)
        if not self._added(graph, task_id):
            # what the definition's own tasks may fail is the definition's to say:
            # a tolerant task added to the run (an agent, anyone with the token)
            # absorbed a failure the definition did not allow - its leaf failed,
            # the run ended completed_with_failures (audit 0.5.6, A1). An added
            # task tolerates failures of added tasks only.
            dependents = [d for d in dependents if not self._added(graph, d)]
        if dependents:
            return all(joins.tolerates_failure((graph.task(d) or {}).get("join")) for d in dependents)
        return (graph.task(task_id) or {}).get("optional") is True

    @staticmethod
    def _added(graph, task_id: str) -> bool:
        """Added to the run after it started - or an instance of a map / loop
        that was (instances name their collector in `template`)."""
        seen = set()
        while task_id and task_id not in seen:
            seen.add(task_id)
            task = graph.task(task_id) or {}
            if task.get("origin") == "added":
                return True
            if task.get("origin") not in ("map", "loop"):
                return False
            task_id = task.get("template")
        return False

    @staticmethod
    def _inside_tolerant_item(graph, task_id: str) -> bool:
        """A task inside an item of a map with a body - at any depth: also in a
        loop or map nested in the item (its `scope`) - whose map tolerates
        failed items (its join rule): a failure or cancel there, and what it
        blocks or cancels, belongs to the item (docs/decisions/control-flow.md, 2d)."""
        task = graph.task(task_id) or {}
        for level in task.get("scope") or []:
            if level.get("kind") != "map":
                continue
            collector = graph.task(graph.id_of(level.get("task")) or "") or {}
            if mapping.has_body(collector) and joins.tolerates_failure(collector.get("join")):
                return True
        return False

    async def _task_outcomes(self, workflow_id: str) -> Dict[str, str]:
        """{task id: completed | failed | skipped | blocked | cancelled} for the
        tasks that reached a final state (the sets this worker maintains)."""
        outcomes: Dict[str, str] = {}
        # later entries win: a cancel stands over a failure not processed yet
        for name, outcome in (("tasks:blocked", joins.BLOCKED), ("tasks:skipped", joins.SKIPPED),
                              ("tasks:failed", joins.FAILED), ("tasks:completed", joins.COMPLETED),
                              ("tasks:cancelled", joins.CANCELLED)):
            for member in await self.redis.smembers(default_sharding.get_workflow_key(name, workflow_id).encode()):
                outcomes[member.decode()] = outcome
        return outcomes

    async def _mark_resolved(self, workflow_id: str, task_id: str, outcome: str,
                             reason: Optional[str] = None, dispatched: bool = False) -> bool:
        """Record that a task is skipped/blocked without running. False if it
        already was. `reason` None: its status was recorded already (validation).
        `dispatched`: it counts as running (an expanded map collector), not pending."""
        return bool(await self.redis.eval(
            _RESOLVE, 3,
            default_sharding.get_workflow_key(f"tasks:{outcome}", workflow_id).encode(),
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            task_id.encode(), outcome.encode(), (reason or "").encode(), workflow_id.encode(),
            b"running_tasks" if dispatched else b"pending_tasks"))

    async def _decide(self, workflow_id: str, graph, candidates: List[str],
                      outcomes: Dict[str, str], trigger: Optional[str] = None) -> Tuple[List[str], List[str]]:
        """Decide open `candidates` by their join rules, given the outcomes of
        the tasks that are final. Returns (ready: admitted - claimed and counted
        - for dispatch, resolved: recorded as skipped/blocked/cancelled)."""
        dependency_map = graph.dependency_map
        state_key = default_sharding.get_workflow_key("state", workflow_id).encode()
        running_key = default_sharding.get_workflow_key("tasks:running", workflow_id).encode()
        ready: List[str] = []
        resolved: List[str] = []
        for dependent in candidates:
            if dependent in outcomes or await self.redis.sismember(running_key, dependent.encode()):
                continue                    # decided already, or dispatched
            deps = dependency_map.get(dependent, [])
            join = (graph.task(dependent) or {}).get("join")
            collector = _is_collector(graph.task(dependent))
            expanded = collector and await self.redis.sismember(
                default_sharding.get_workflow_key("tasks:expanded", workflow_id).encode(), dependent.encode())
            if expanded and not graph.instances(dependent):
                # another worker is expanding it right now (or it has zero items -
                # _expand collects those itself): its instances are not committed
                # yet. Their completions decide the collector again later. Unless
                # that worker died at it: _expand takes the guard over and expands.
                admitted, done = await self._expand(workflow_id, graph, dependent, trigger)
                ready += admitted
                resolved += done
                continue
            if expanded:
                # a collector waits for its instances, under its join rule (a map's)
                decision = joins.evaluate(join, {d: outcomes.get(d, joins.OPEN) for d in graph.instances(dependent)})
            else:
                # (a collector's own join is for its instances; before them it needs its dependencies)
                decision = joins.evaluate(None if collector else join,
                                          {d: outcomes.get(d, joins.OPEN) for d in deps})
            if decision == joins.READY and collector and loops.is_loop(graph.task(dependent)):
                if expanded:                  # an iteration is done: until, the limit - or the next one
                    admitted, done = await self._loop_step(workflow_id, graph, dependent, outcomes)
                else:
                    admitted, done = await self._expand(workflow_id, graph, dependent, trigger)
                ready += admitted
                resolved += done
                continue
            if decision == joins.READY and collector:
                if expanded:
                    if (graph.task(dependent) or {}).get("cancel_remaining") is True:
                        for d in graph.instances(dependent):          # enough items: stop the rest
                            if outcomes.get(d, joins.OPEN) != joins.OPEN:
                                continue
                            index = (graph.task(d) or {}).get("item_index")
                            for t in graph.item_tasks(dependent, index) if index is not None else [d]:
                                if outcomes.get(t, joins.OPEN) == joins.OPEN:   # every open task of the item
                                    await self.request_cancel(
                                        workflow_id, t, f"cancel_remaining: {graph.key_of(dependent)} has what it needs")
                    await self._collect(workflow_id, graph, dependent, outcomes)
                else:
                    admitted, done = await self._expand(workflow_id, graph, dependent, trigger)
                    ready += admitted
                    resolved += done
                continue
            if decision == joins.READY:
                if await self._admit(workflow_id, dependent, deps, dependency_map):
                    ready.append(dependent)         # claimed and counted when it is sent (_dispatch)
                    if (graph.task(dependent) or {}).get("cancel_remaining") is True:
                        # the quorum is there: stop the dependencies still open
                        for d in deps:
                            if outcomes.get(d, joins.OPEN) == joins.OPEN:
                                await self.request_cancel(
                                    workflow_id, d, f"cancel_remaining: {graph.key_of(dependent)} has what it needs")
            elif decision in (joins.SKIP, joins.BLOCK, joins.CANCEL):
                outcome = {joins.SKIP: "skipped", joins.BLOCK: "blocked", joins.CANCEL: "cancelled"}[decision]
                rule = "" if joins.is_default(join) else f" (join {join!r})"
                # name the dependency that decided it (a failure before a cancel before a skip)
                rank = {joins.FAILED: 0, joins.BLOCKED: 0, joins.CANCELLED: 1, joins.SKIPPED: 2}
                upstream = min((d for d in deps if outcomes.get(d) in rank),
                               key=lambda d: rank[outcomes[d]], default=None)
                reason = (f"Upstream task {graph.key_of(upstream)} was {outcomes[upstream]}{rule}"
                          if upstream else f"Its dependencies cannot be met{rule}")
                if await self._mark_resolved(workflow_id, dependent, outcome, reason, dispatched=expanded):
                    if outcome in ("blocked", "cancelled") and self._inside_tolerant_item(graph, dependent):
                        await self.redis.sadd(default_sharding.get_workflow_key(
                            run_progress.ABSORBED, workflow_id).encode(), dependent.encode())
                    if outcome == "blocked":
                        # the failed tasks at the root - resume unblocks it when they run again
                        causes = set()
                        for d in deps:
                            if outcomes.get(d) == joins.FAILED:
                                causes.add(d)
                            elif outcomes.get(d) == joins.BLOCKED:
                                by = await self.redis.hget(
                                    default_sharding.get_task_key(d, workflow_id).encode(), b"blocked_by")
                                causes |= set((by or b"").decode().split(",")) - {""}
                        if causes:
                            await self.redis.hset(default_sharding.get_task_key(dependent, workflow_id).encode(),
                                                  b"blocked_by", ",".join(sorted(causes)).encode())
                    resolved.append(dependent)
        return ready, resolved

    # ---------------------------------------------------------------- map (core/mapping.py)

    async def _once(self, workflow_id: str, guard: str, member: str, work):
        """Run `work()` once per (guard, member) - two DependencyWorkers must not
        expand / step / collect the same collector twice. If it fails, the
        guard is released so the redelivered message does it (it used to stay
        set: a crash in between left a loop or map waiting forever)."""
        key = default_sharding.get_workflow_key(guard, workflow_id).encode()
        holders = default_sharding.get_workflow_key(f"{guard}:holders", workflow_id).encode()
        holder = f"{self.config.worker_id}|{_BOOT}".encode()
        if not await self.redis.eval(_GUARD_TAKE, 2, key, holders, member.encode(), holder):
            # done - or held: by a live worker (it is at it), or by one that died
            # at it (a crash is no exception: the guard stayed, and the map waited
            # forever for instances "another worker is committing") - take that over
            if not await self._take_over(holders, member, holder):
                return None
        try:
            result = await work()
        except Exception:
            await self.redis.srem(key, member.encode())
            await self.redis.hdel(holders, member.encode())
            raise
        await self.redis.hdel(holders, member.encode())      # done: nobody holds it
        return result

    async def _take_over(self, holders: bytes, member: str, holder: bytes) -> bool:
        """A guard whose work is unfinished (it still has a holder) and whose
        holder died: this worker id under another boot (restarted), or a
        worker with no heartbeat. True if this caller took it over."""
        held = await self.redis.hget(holders, member.encode())
        if not held:
            return False                               # done (or taken before holders were kept)
        worker, _, boot = held.decode().partition("|")
        if worker == self.config.worker_id:
            dead = boot != _BOOT                       # our own previous process
        else:
            dead = not await is_alive(self.redis, self.config.worker_type, worker)
        if not dead:
            return False
        taken = await self.redis.eval(_GUARD_TAKE_OVER, 1, holders, member.encode(), held, holder)
        if taken:
            logger.warning(f"Taking over {holders.decode()} {member} from {held.decode()} - it died at it")
        return bool(taken)

    async def _expand(self, workflow_id: str, graph, collector_id: str,
                      trigger: Optional[str] = None) -> Tuple[List[str], List[str]]:
        """A map collector's dependencies are met: resolve its list and commit
        one instance per item (a new version of the graph). Returns the
        instances (ready, resolved) - decided at once, their dependencies are
        the collector's, which are met. Once per collector."""
        done = await self._once(workflow_id, "tasks:expanded", collector_id,
                                lambda: self._expand_now(workflow_id, graph, collector_id, trigger))
        return done if done is not None else ([], [])

    async def _expand_now(self, workflow_id: str, graph, collector_id: str,
                          trigger: Optional[str]) -> Tuple[List[str], List[str]]:
        key = lambda name: default_sharding.get_workflow_key(name, workflow_id).encode()
        collector = graph.task(collector_id) or {}
        state_key = key("state")
        is_loop = loops.is_loop(collector)
        # it is in progress from now on (as if dispatched): running, status "mapping" / "looping"
        await self.redis.hincrby(state_key, b"running_tasks", 1)
        await self.redis.hincrby(state_key, b"pending_tasks", -1)
        await self.redis.hset(default_sharding.get_task_key(collector_id, workflow_id).encode(), mapping={
            b"status": b"looping" if is_loop else b"mapping", b"workflow_id": workflow_id.encode(),
            b"started_at": datetime.utcnow().isoformat().encode()})
        if is_loop:
            try:
                made = loops.iteration_tasks(collector, 1)
            except loops.LoopError as e:
                await self._fail_collector(workflow_id, collector_id, str(e))
                return [], []
            return await self._commit_instances(workflow_id, collector_id, made, self._cause(
                graph, collector, "loop", trigger, iteration=1))
        try:
            spec = collector.get("map")
            literal = isinstance(spec, list)              # the author's list: as written (core/scopes.py)
            if literal:
                items = spec
            else:
                value = await _resolve_reference(self.redis, spec.strip()[2:-1], workflow_id)
                if value is _NOT_A_REFERENCE or isinstance(value, _Missing):
                    raise mapping.MapError(f"map {spec}: " + getattr(value, "reason", "not a task of this workflow"))
                items = await materialize(self.redis, value)
            made = mapping.instances(collector, items, raw=literal)
        except mapping.MapError as e:
            await self._fail_collector(workflow_id, collector_id, str(e))
            return [], []
        if not made:
            await self._collect(workflow_id, graph, collector_id, {})        # zero items: []
            return [], []
        if len(graph.tasks) + len(made) > mapping.MAX_RUN_TASKS:
            await self._fail_collector(workflow_id, collector_id,
                                       f"the map would add {len(made)} tasks - the run would have "
                                       f"{len(graph.tasks) + len(made)}, at most {mapping.MAX_RUN_TASKS}")
            return [], []
        # items: how many items; tasks: how many tasks they made, when a body has
        # several (`items` counted the tasks: "4 item(s)" for 2 items of draft + polish)
        counts = {"items": len(items)} if len(made) == len(items) else {"items": len(items), "tasks": len(made)}
        return await self._commit_instances(workflow_id, collector_id, made, self._cause(
            graph, collector, "map", trigger, **counts))

    @staticmethod
    def _cause(graph, collector: Dict, kind: str, trigger: Optional[str], **detail) -> Dict:
        """A commit's cause: what expanded, where it is (scope), and the task
        whose completion triggered it (`after`) - "why does this node exist"
        answered by the history alone."""
        cause = {"kind": kind, "task": collector.get("key") or collector.get("id"), **detail}
        if collector.get("scope"):
            cause["scope"] = collector["scope"]
        if trigger:
            cause["after"] = graph.key_of(trigger)
        return cause

    async def _commit_instances(self, workflow_id: str, collector_id: str, made: List[Dict],
                                cause: Dict) -> Tuple[List[str], List[str]]:
        """Commit a collector's new instances (a new version of the graph; the
        collector's dependency-index entry: all its instances), then decide
        them - their dependencies may be met already."""
        for attempt in range(self.COMMIT_ATTEMPTS):          # HEAD moved: commit on top of it
            parent = await commits.ensure_definition_commit(self.redis, workflow_id)
            # the run's size limit, checked against the graph this commit builds on:
            # checked once before the loop, maps expanding at the same time each
            # passed it and together went over it (audit 0.5.6, C5) - the commit
            # only lands on the HEAD it was checked against
            graph = await run_graph.load(self.redis, workflow_id)
            # committed already - by the worker this expansion was taken over
            # from: it was slow, not dead (no heartbeat for 60 s), and finished
            # after all. Instance names are fixed (`fetch[0]`, `step#2`), their ids
            # not: committed again, every item ran twice (audit 0.5.6, C6)
            if graph and any(graph.id_of(t.get("key") or "") for t in made):
                logger.warning(f"Workflow {workflow_id}: the {cause['kind']} of {collector_id} was committed "
                               f"by another worker meanwhile - not again")
                return [], []
            if graph and len(graph.tasks) + len(made) > mapping.MAX_RUN_TASKS:
                await self._fail_collector(
                    workflow_id, collector_id,
                    f"{cause['kind']} {cause.get('task')} would add {len(made)} tasks - the run "
                    f"would have {len(graph.tasks) + len(made)}, at most {mapping.MAX_RUN_TASKS}")
                return [], []
            all_instances = (graph.instances(collector_id) if graph else []) + [
                t["id"] for t in made if t.get("item_final", True)]
            if attempt:
                await asyncio.sleep(random.uniform(0, 0.02))  # many maps at once: not in lockstep
            try:
                # also while the run is paused: a pause stops starts, not the run's own structure -
                # the instances are committed and decided now, and sent after the resume (_send
                # refuses them while paused). Refused as "finished", the map stayed `mapping`
                # with no instances: its once-guard was done, the resume had nothing to retry.
                # Tasks added through the API are still refused during a pause.
                await commits.commit_nodes(self.redis, workflow_id, parent, made, cause,
                                           allowed=EXPANDABLE_STATUSES,
                                           index_updates={collector_id: all_instances})
                break
            except commits.CommitConflict:
                continue
            except commits.NotAddable:
                return [], []                                 # the run finished meanwhile
            except ValueError as e:
                # a limit of the run's history (the number of its commits): the
                # collector fails and says which - it was retried until the message
                # was dead-lettered, and the map stayed `mapping` (audit 0.5.6, A4)
                await self._fail_collector(workflow_id, collector_id,
                                           f"could not add the {cause['kind']}'s tasks: {e}")
                return [], []
        else:
            await self._fail_collector(workflow_id, collector_id, f"could not add the {cause['kind']}'s tasks (busy)")
            return [], []
        await run_graph.index_tasks(self.redis, workflow_id, [t["id"] for t in made])
        logger.info(f"Workflow {workflow_id}: {cause} -> {len(made)} task(s)")
        graph = await run_graph.load(self.redis, workflow_id)
        return await self._decide(workflow_id, graph, [t["id"] for t in made], await self._task_outcomes(workflow_id))

    async def _loop_step(self, workflow_id: str, graph, collector_id: str,
                         outcomes: Dict[str, str]) -> Tuple[List[str], List[str]]:
        """A loop's latest iteration has completed: `until` met, or the limit
        reached - the loop completes with the iteration's result (or fails,
        on_limit: fail); else the next iteration is committed. Once per
        iteration."""
        # all tasks of the iterations (until uses the body tasks by name), not
        # only the final ones the loop waits for
        tasks = [graph.task(t) for t in graph.all_instances(collector_id)]
        n = max(t.get("iteration", 1) for t in tasks)
        done = await self._once(workflow_id, "tasks:loop_steps", f"{collector_id}#{n}",
                                lambda: self._loop_step_now(workflow_id, graph, collector_id, tasks, n))
        return done if done is not None else ([], [])

    async def _loop_step_now(self, workflow_id: str, graph, collector_id: str, tasks: List[Dict],
                             n: int) -> Tuple[List[str], List[str]]:
        collector = graph.task(collector_id) or {}
        spec = collector["loop"]
        current = {t["loop_key"]: t["id"] for t in tasks if t.get("iteration") == n}
        results = {}
        for local_key, task_id in current.items():
            raw = await self.redis.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"result")
            results[local_key] = await materialize(self.redis, json.loads(raw)) if raw else None
        # results are by the author's names (`until` uses them); the body's
        # names may carry an outer level's suffix (a loop in a map item)
        base = {t["key"]: t.get("base_key", t["key"]) for t in spec.get("tasks") or []}
        final_id = current[base.get(loops.final_key(spec), loops.final_key(spec))]
        try:
            finished = loops.done(spec, results, n)
        except loops.LoopError as e:
            await self._fail_collector(workflow_id, collector_id, str(e))
            return [], []
        limit = spec.get("max_iterations")
        if not finished and n < limit:
            made = loops.iteration_tasks(collector, n + 1, previous_final_id=final_id)
            return await self._commit_instances(workflow_id, collector_id, made, self._cause(
                graph, collector, "loop", final_id, iteration=n + 1))
        task_key = default_sharding.get_task_key(collector_id, workflow_id).encode()
        await self.redis.hset(task_key, mapping={b"iterations": str(n).encode(),
                                                 b"until_met": b"1" if finished else b"0"})
        if not finished and spec.get("until") and spec.get("on_limit") != "fail":
            # ended at its limit, its condition not met: the run says so
            # (completed_with_warnings); a loop without `until` runs exactly
            # max_iterations times - that is its normal end
            await self.redis.hset(task_key, b"ended", b"limit")
            await self.redis.sadd(default_sharding.get_workflow_key(run_progress.LIMITED, workflow_id).encode(),
                                  collector_id.encode())
            logger.warning(f"Workflow {workflow_id}: loop {graph.key_of(collector_id)} ended at max_iterations "
                           f"({n}) - until '{spec.get('until')}' not met")
        if not finished and spec.get("on_limit") == "fail":
            await self._fail_collector(workflow_id, collector_id,
                                       f"until '{spec.get('until')}' not met after {n} iterations (max_iterations)")
            return [], []
        raw = await self.redis.hget(default_sharding.get_task_key(final_id, workflow_id).encode(), b"result")
        await self._complete_collector(workflow_id, collector_id, json.loads(raw) if raw else None)
        return [], []

    async def _collect(self, workflow_id: str, graph, collector_id: str, outcomes: Dict[str, str]) -> None:
        """Complete a map collector with its instances' results in item order
        (None for one that did not complete) - reported like any completion."""
        await self._once(workflow_id, "tasks:collected", collector_id,
                         lambda: self._collect_now(workflow_id, graph, collector_id, outcomes))

    async def _collect_now(self, workflow_id: str, graph, collector_id: str, outcomes: Dict[str, str]) -> None:
        results = []
        for instance in graph.instances(collector_id):
            raw = (await self.redis.hget(default_sharding.get_task_key(instance, workflow_id).encode(), b"result")
                   if outcomes.get(instance) == joins.COMPLETED else None)
            results.append(json.loads(raw) if raw else None)
        await self._complete_collector(workflow_id, collector_id, await store_value(self.redis, workflow_id, results))

    async def _complete_collector(self, workflow_id: str, collector_id: str, stored: Any) -> None:
        """Record a collector's result and report it like any completion."""
        encoded = json.dumps(stored).encode()
        # recorded and reported in one transaction: it runs once (a once-guard), so
        # a crash in between left a completed collector nobody heard
        pipe = self.redis.pipeline(transaction=True)
        pipe.hset(default_sharding.get_task_key(collector_id, workflow_id).encode(), mapping={
            b"status": b"completed", b"result": encoded, b"workflow_id": workflow_id.encode(),
            b"completed_at": datetime.utcnow().isoformat().encode()})
        pipe.xadd(default_sharding.get_stream_key("task:completed", workflow_id).encode(), {
            b"workflow_id": workflow_id.encode(), b"task_id": collector_id.encode(), b"result": encoded,
            b"worker_id": self.config.worker_id.encode(), b"timestamp": datetime.utcnow().isoformat().encode()})
        await pipe.execute()

    async def _fail_collector(self, workflow_id: str, collector_id: str, error: str) -> None:
        """A map that cannot expand fails like a task that failed for good."""
        logger.warning(f"Workflow {workflow_id}: map {collector_id} failed: {error}")
        pipe = self.redis.pipeline(transaction=True)        # recorded and reported together
        pipe.hset(default_sharding.get_task_key(collector_id, workflow_id).encode(), mapping={
            b"status": b"failed", b"error": error.encode(), b"workflow_id": workflow_id.encode(),
            b"failed_at": datetime.utcnow().isoformat().encode()})
        pipe.sadd(default_sharding.get_workflow_key("tasks:failed", workflow_id).encode(), collector_id.encode())
        pipe.xadd(default_sharding.get_stream_key("task:permanently_failed", workflow_id).encode(), {
            b"workflow_id": workflow_id.encode(), b"task_id": collector_id.encode(), b"status": b"failed",
            b"error": error.encode(), b"timestamp": datetime.utcnow().isoformat().encode()})
        await pipe.execute()

    async def _release_ready(self, workflow_id: str, reason: str) -> None:
        """A repair sweep, for a message delivered again (its first handling may
        have died midway): decide every task that is not final and not sent by
        its join rule - those ready are sent (claimed in the sending script: a
        task already sent is skipped), the rest are left. A map's instances
        committed but not all sent when the worker died used to stay unsent -
        the map's guard said it was expanded."""
        graph = await run_graph.load(self.redis, workflow_id)
        if not graph or await is_workflow_finished(self.redis, workflow_id):
            return
        outcomes = await self._task_outcomes(workflow_id)
        open_tasks = [t for t in graph.task_ids if t not in outcomes]
        ready, resolved = await self._decide(workflow_id, graph, open_tasks, outcomes)
        for task_id in resolved:
            ready += await self._evaluate_dependents(workflow_id, task_id)
        if ready:
            logger.info(f"Workflow {workflow_id}: {reason} - sending {len(ready)} task(s) not sent before")
        await self._dispatch(workflow_id, ready, triggered_by=None)

    async def _evaluate_dependents(self, workflow_id: str, task_id: str) -> List[str]:
        """`task_id` reached a final state: decide each dependent by its join
        rule (_decide); the dependents of those skipped/blocked/cancelled are
        decided in turn. Returns the tasks admitted for dispatch. Replaces
        "skip/block everything downstream": a merge after a choice
        (any_succeeded) or a quorum (min_succeeded) runs instead."""
        graph = await run_graph.load(self.redis, workflow_id)
        if not graph:
            return []
        ready: List[str] = []
        frontier = [task_id]
        while frontier:
            upstream = frontier.pop(0)
            graph = await run_graph.load(self.redis, workflow_id) or graph   # a map may have expanded
            outcomes = await self._task_outcomes(workflow_id)
            admitted, resolved = await self._decide(workflow_id, graph, graph.dependents(upstream), outcomes,
                                                    trigger=upstream)
            ready += admitted
            frontier += resolved
        return ready

    async def handle_tasks_added(self, workflow_id: str, data: Dict):
        """Tasks were committed to a running run (POST /workflows/{id}/tasks):
        decide each by its join rule now - its dependencies may be complete
        already, so no completion would trigger it. Those not decidable yet are
        decided when a dependency finishes (the graph at HEAD includes them)."""
        task_ids = json.loads(data.get("task_ids") or "[]")
        if not task_ids or await is_workflow_finished(self.redis, workflow_id):
            return
        graph = await run_graph.load(self.redis, workflow_id)
        if not graph:
            return
        ready, resolved = await self._decide(workflow_id, graph, task_ids, await self._task_outcomes(workflow_id))
        for task_id in resolved:
            ready += await self._evaluate_dependents(workflow_id, task_id)
        logger.info(f"Workflow {workflow_id}: {len(task_ids)} task(s) added, {len(ready)} ready now")
        await self._dispatch(workflow_id, ready, triggered_by=data.get("commit"))
        await self.check_workflow_status_transition(workflow_id)
        await self.check_workflow_completion(workflow_id)

    async def _dispatch(self, workflow_id: str, task_ids: List[str], triggered_by: Optional[str] = None) -> None:
        """Emit admitted tasks to task:ready, with their parameters resolved."""
        if not task_ids:
            return
        graph = await run_graph.load(self.redis, workflow_id)
        for ready_task_id in task_ids:
            task_data = graph.task(ready_task_id) if graph else None
            if not task_data:
                continue
            resolved_task = await self.resolve_task_parameters(task_data.copy(), workflow_id)
            if await self._reuse_instance(workflow_id, ready_task_id, task_data, resolved_task):
                continue
            # All tasks go to task:ready (timer tasks too - the TimerWorker sleeps them)
            if not await self._send(workflow_id, ready_task_id, resolved_task,
                                    counter=run_progress.dispatch_counter(task_data), from_pending=True):
                continue                       # another caller sent it
            await self.event_store.store_event(
                event_type=EventType.TASK_READY,
                workflow_id=workflow_id,
                task_id=ready_task_id,
                level=EventLevel.IMPORTANT,
                data={'is_initial': False, 'triggered_by': triggered_by,
                      'dependencies': task_data.get('dependencies', [])}
            )
            logger.info(f"Emitted ready task {ready_task_id}")

    async def _send(self, workflow_id: str, task_id: str, resolved_task: Optional[Dict], counter: bytes = b"",
                    from_pending: bool = False) -> bool:
        """Claim a task, count it and send it to task:ready - one Lua script.
        False: another caller claimed it first, or the run is paused (it stays
        pending; the resume sends it). `resolved_task` None: claim only.

        In a replay with required reuse every path to a handler passes here (the start of the run,
        a completion, the repair sweep, a resume): a protected task is reused by its recorded input
        or refused - never sent (core/required_reuse.py). False then too."""
        if resolved_task is not None:
            name = resolved_task.get("key") or resolved_task.get("name")
            required, problem = await self._required_reuse(workflow_id)
            if problem or (name and name in required):
                await self._reuse_or_refuse(workflow_id, task_id, resolved_task, name or task_id, counter,
                                            from_pending, problem=problem)
                return False
        message = [] if resolved_task is None else [
            b"workflow_id", workflow_id.encode(), b"task_id", task_id.encode(),
            b"task", json.dumps(resolved_task).encode(), b"timestamp", datetime.utcnow().isoformat().encode()]
        return 1 == (await self.redis.eval(
            _CLAIM_AND_SEND, 3,
            default_sharding.get_workflow_key("tasks:running", workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            default_sharding.get_stream_key("task:ready", workflow_id).encode(),
            task_id.encode(), counter or b"", b"1" if from_pending else b"0", *message))

    async def _required_reuse(self, workflow_id: str):
        """(the names this replay must reuse, None) - empty for a run that is no protected replay;
        or (empty, why its stored requirement cannot be verified): missing, unreadable or
        inconsistent - then no task of the run is sent (core/required_reuse.verify). One round
        trip: the plan's two fields and the separate record."""
        try:
            pipe = self.redis.pipeline(transaction=False)
            pipe.hmget(plan_key(workflow_id), [b"require_reuse", b"require_reuse_sha256"])
            pipe.get(required_reuse.marker_key(workflow_id))
            (names, digest), marker = await pipe.execute()
        except Exception as e:                          # a record of another type, unreadable
            return set(), f"its record cannot be read ({type(e).__name__})"
        return required_reuse.verify(names, digest, marker)

    async def _reuse_or_refuse(self, workflow_id: str, task_id: str, task: Dict, name: str,
                               counter: bytes, from_pending: bool, problem: Optional[str] = None) -> None:
        """A protected task: the original's result by its recorded input, else failed with the
        reason - in one script with its claim and counters; it never reaches task:ready. Paused:
        nothing happens, the resume decides again. `problem`: the requirement itself cannot be
        verified - refused without trying reuse."""
        if problem:
            why = f"the replay's required reuse cannot be verified: {problem}"
        elif task.get("unresolved"):
            why = f"its input could not be resolved ({', '.join(map(str, task['unresolved']))})"
        else:
            original = await self.redis.hget(plan_key(workflow_id), b"replay_of")
            why = await self._reuse_by_input(workflow_id, task_id, task, task, original.decode(), name) \
                if original else "the run is no replay"
            if why is True:
                return                                    # reused (or paused / claimed by another caller)
        error = f"Required reuse refused: {name} could not take the original's result - {why}"
        now = datetime.utcnow().isoformat().encode()
        fields = {b"status": b"failed", b"error": error.encode(), b"failed_at": now,
                  b"workflow_id": workflow_id.encode(), b"required_reuse": b"refused",
                  b"replay_decision": f"refused: {why}".encode()}
        message = {b"workflow_id": workflow_id.encode(), b"task_id": task_id.encode(), b"status": b"failed",
                   b"error": error.encode(), b"timestamp": now}
        refused = await self.redis.eval(
            _CLAIM_AND_REFUSE, 5,
            default_sharding.get_workflow_key("tasks:running", workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            default_sharding.get_workflow_key("tasks:failed", workflow_id).encode(),
            default_sharding.get_stream_key("task:permanently_failed", workflow_id).encode(),
            task_id.encode(), counter or b"", b"1" if from_pending else b"0", len(fields),
            *[x for kv in fields.items() for x in kv], *[x for kv in message.items() for x in kv])
        if refused == 1:
            logger.warning(f"Replay {workflow_id}: {name} refused - required reuse: {why}")

    async def _reuse_instance(self, workflow_id: str, task_id: str, task_data: Dict, resolved: Dict) -> bool:
        """In a replay: a task of a map's or loop's body (`fetch[3]`, `improve[0]#2`)
        whose original - the task of the same name in the replayed run - completed
        with the same type and the same input takes that result instead of running.

        The replay plan decides per task of the definition; a map or loop whose
        body changed runs again as a whole - its instances used to run again
        even when their own work was the same (a corrected parser fetched every
        paper again). True if the task was completed this way."""
        if resolved.get("unresolved") or "map" in task_data or "loop" in task_data \
                or task_data.get("protocol") == "validation/v1" or replay_rules.always_runs(task_data):
            return False
        plan = await self.redis.hmget(plan_key(workflow_id), [b"replay_of", b"check", b"forced"])
        if not plan[0]:
            return False
        original = plan[0].decode()
        name = task_data.get("key") or task_data.get("name")
        scope = task_data.get("scope") or []
        checked = name in set(json.loads(plan[1] or b"[]"))
        # forced (from_task and below it, a plain replay): runs - its map items too
        if scope and scope[0].get("task") in set(json.loads(plan[2] or b"[]")):
            return False
        if not scope and not checked:
            return False
        decision = await self._reuse_by_input(workflow_id, task_id, task_data, resolved, original, name)
        # in a replay with required reuse every instance considered records why (what ran, and why)
        if checked or (scope and await self._required_reuse(workflow_id) != (set(), None)):
            await self.redis.hset(default_sharding.get_task_key(task_id, workflow_id).encode(),
                                  b"replay_decision", b"checked-reused" if decision is True else
                                  f"checked-ran: {decision}".encode())
        return decision is True

    async def _original_reader(self, original: str):
        """Where a replay's original is read: Redis while it is there, else its
        archived manifest (read once, kept while replays of it run) - the same
        calls answer both (ManifestRedis), so an original archived during its
        replay is read consistently. None if it is in neither."""
        if await self.redis.exists(default_sharding.get_workflow_key("state", original).encode()):
            return self.redis
        cached = self._archived_originals.get(original)
        if cached is not None:
            return cached
        from ..core.archive import ManifestRedis, archived_run
        manifest = await archived_run(original)
        if manifest is None:
            return None
        reader = ManifestRedis(manifest)
        self._archived_originals.set(original, reader)
        return reader

    async def _reuse_by_input(self, workflow_id: str, task_id: str, task_data: Dict, resolved: Dict,
                              original: str, name: str):
        """True if reused; else why not (the first difference - a string)."""
        reader = await self._original_reader(original)
        if reader is None:
            return "the original is gone"
        source = await run_graph.load(reader, original)
        source_id = source.id_of(name) if source and name else None
        if not source_id:
            return "not in the original"
        source_key = default_sharding.get_task_key(source_id, original).encode()
        status, result, source_files, source_inputs, source_origin, source_defaults = await reader.hmget(
            source_key, [b"status", b"result", b"files", b"input_files", b"reused_from", handler_defaults.FIELD])
        if status != b"completed" or result is None:
            return "the original did not complete"
        source_task = source.task(source_id) or {}
        if (source_task.get("protocol"), source_task.get("method")) != (task_data.get("protocol"), task_data.get("method")):
            return "another task type"
        from ..core.task_record import get_input
        source_input, missing = await get_input(reader, original, source_id)
        protocol = task_data.get("protocol")
        if missing or source_input is None:
            return "the original's input cannot be reconstructed"
        if _same_input(source_input, protocol) != _same_input(resolved.get("params", {}), protocol):
            from ..core.fingerprint import first_difference
            return f"input differs at {first_difference(source_input, resolved.get('params', {}), protocol)}"
        # the handler defaults it would run with (gleitzeit.yaml) too (audit 0.5.6, R4)
        why = await handler_defaults.difference(self.redis, protocol, resolved.get("params"), source_defaults)
        if why:
            return why
        # the files it reads (files:) and the images it looks at (images:) must be
        # the same too - by their content
        params_ = resolved.get("params") or {}
        specs = [s for param in run_files.READ_PARAMS for s in run_files.specs_of(params_.get(param))]
        if specs:
            try:
                now = run_files.input_signature(await run_files.resolve_inputs(self.redis, workflow_id, task_id, specs))
                then = run_files.input_signature(json.loads(source_inputs)) if source_inputs else None
            except Exception:
                return "its files cannot be compared"
            if now != then:
                return "the files it reads differ"
        try:
            value = json.loads(result)
        except ValueError:
            value = None
        why = await replay_rules.missing_evidence(self.redis, value, source_files)
        if why:
            return why                        # never a completed task without its value
        try:
            if contains_ref(value):
                result = json.dumps(await copy_blobs(self.redis, value, workflow_id)).encode()
        except ValueError:
            pass
        now = datetime.utcnow().isoformat().encode()
        # claimed, counted, completed and announced in one Lua script (a crash in
        # between left it claimed and never completed)
        fields = {b"status": b"completed", b"result": result, b"completed_at": now,
                  b"workflow_id": workflow_id.encode(), **_provenance(original, source_id, source_origin),
                  **({b"files": source_files} if source_files else {}),           # its files: records by hash
                  **({b"input_files": source_inputs} if source_inputs else {}),
                  **({handler_defaults.FIELD: source_defaults} if source_defaults is not None else {})}
        message = {b"workflow_id": workflow_id.encode(), b"task_id": task_id.encode(), b"result": result,
                   b"worker_id": self.config.worker_id.encode(), b"timestamp": now}
        claimed = await self.redis.eval(
                _CLAIM_AND_REUSE, 4,
                default_sharding.get_workflow_key("tasks:running", workflow_id).encode(),
                default_sharding.get_workflow_key("state", workflow_id).encode(),
                default_sharding.get_task_key(task_id, workflow_id).encode(),
                default_sharding.get_stream_key("task:completed", workflow_id).encode(),
                task_id.encode(), run_progress.dispatch_counter(task_data), len(fields),
                *[x for kv in fields.items() for x in kv], *[x for kv in message.items() for x in kv])
        if claimed == 2:
            return True                       # the run is paused - it stays pending, the resume decides again
        if not claimed:
            return True                       # another caller claimed it - not ours to run either
        logger.info(f"Replay {workflow_id}: {name} reuses {original}/{source_id} (same work, same input)")
        return True

    async def _admit(self, workflow_id: str, task_id: str, dependencies,
                     dependency_graph: Dict[str, List[str]]) -> bool:
        """A ready task's last gate: its validation dependencies, then the claim.

        True: dispatch it now (this caller claimed it). False: a validation
        skipped/blocked it (resolved downstream) or failed it, or another
        caller already claimed it.
        """
        outcome = await self._check_validation_dependencies(workflow_id, task_id, dependencies)
        if outcome in ("skipped", "blocked"):
            # Resolved without running: resolve everything downstream the same
            # way, so the workflow can finish
            await self._resolve_without_running(workflow_id, task_id, outcome, dependency_graph)
            return False
        if outcome == "failed":
            return False            # RetryWorker -> permanent failure -> workflow fails
        # Not claimed here: the claim, its counters and the message to task:ready
        # are one Lua script (_send) - claiming first and sending later left a
        # task claimed and never sent when a worker died in between. Two callers
        # may both admit it; the script lets one send it.
        return not await self.redis.sismember(
            default_sharding.get_workflow_key("tasks:running", workflow_id).encode(),
            task_id.encode())

    # How each task status counts for the workflow's *in-progress* status
    _ACTIVE_TASK_STATUSES = {"pending", "queued", "routed", "validating", "executing", "running",
                             "retry_pending", "rewound", ""}
    _DONE_TASK_STATUSES = TASK_FINAL

    async def compute_workflow_status(self, workflow_id: str) -> tuple[Optional[str], Dict[str, int]]:
        """
        Compute the in-progress status of a workflow from its tasks' states.

        Returns (status, counts). status is one of "running", "waiting",
        "scheduled", "paused" - or None when there is nothing to change: the
        workflow definition can't be read, or every task is done (finishing a
        workflow is check_workflow_completion's job, not this one's).
        """
        # the shared rule (core/run_progress.py - the reconciliation uses it too)
        counts = await run_progress.count_tasks(self.redis, workflow_id)
        if sum(counts.values()) == 0 or run_progress.open_tasks(counts) == 0:
            # nothing to read, or all done - finishing is check_workflow_completion's job
            return None, counts
        return run_progress.progress_status(counts), counts

    async def check_workflow_status_transition(self, workflow_id: str):
        """Check if workflow status should transition based on actual task states (stateless)"""
        try:
            # Get current workflow state
            state_key = default_sharding.get_workflow_key("state", workflow_id)
            workflow_state = await self.redis.hgetall(state_key.encode())

            if not workflow_state:
                return

            current_status = workflow_state.get(b"status", b"running").decode()
            if b"paused_at" in workflow_state:
                return                   # paused (core/pause.py): it stays "paused" until resumed

            # Only check transitions for active workflows
            if current_status not in ["running", "waiting", "scheduled", "pending", "paused"]:
                return

            # The in-flight counters say whether the status can change at all:
            # a running run with a running task stays running. Reading every
            # task's status after each completion was O(N) per completion -
            # 78% of all Redis commands in a map of 300 items. When the
            # counters suggest a change, it is decided from the task states.
            in_flight = {f: int(workflow_state.get(f"{f}_tasks".encode(), b"0") or 0)
                         for f in ("running", "waiting", "scheduled")}
            if current_status == "running" and in_flight["running"] > 0:
                return

            # Compute workflow status from actual task states
            new_status, task_counts = await self.compute_workflow_status(workflow_id)

            # Update status if it changed - only if it is still what was read (one script)
            if new_status is not None and new_status != current_status:
                shard = default_sharding.get_shard(workflow_id)
                changed = await self.redis.eval(
                    _TRANSITION, 3, state_key.encode(),
                    f"{{shard:{shard}}}:workflows:by_status:{current_status}".encode(),
                    f"{{shard:{shard}}}:workflows:by_status:{new_status}".encode(),
                    current_status, new_status, workflow_id, time.time())
                if changed:
                    logger.info(f"Transitioning workflow {workflow_id} from {current_status} to {new_status} "
                                f"(task counts: {task_counts})")
                else:
                    logger.info(f"Workflow {workflow_id}: status changed meanwhile - {new_status} not written")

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
            # A failure counts once this worker has processed it (absorbed or
            # hard fail): the RetryWorker adds the task to tasks:failed before
            # that, and a completion in between ended the run as "failed" with
            # the absorption not yet recorded. Until then the task is open.
            processed = await self.redis.smembers(
                default_sharding.get_workflow_key("tasks:failure_counted", workflow_id).encode())
            failed_count = len(failed_set & processed)
            cancelled_count = await self.redis.scard(
                default_sharding.get_workflow_key("tasks:cancelled", workflow_id).encode())

            # The shared rule (core/run_progress.py - the reconciliation uses it too)
            accounted_tasks = completed + skipped_count + blocked_count + failed_count + cancelled_count
            counts = run_progress.empty_counts()
            counts.update(completed=completed, skipped=skipped_count, blocked=blocked_count,
                          failed=failed_count, cancelled=cancelled_count,
                          pending=max(0, total - accounted_tasks))
            absorbed_failed, absorbed_cancelled, absorbed_blocked = await run_progress.absorbed(self.redis, workflow_id)
            final = run_progress.final_status(counts, absorbed_failed, absorbed_cancelled, absorbed_blocked,
                                              await run_progress.limited(self.redis, workflow_id)) if total > 0 else None

            if final:
                workflow_status = final.encode()
                # Finish only if no tasks were added meanwhile (total_tasks is
                # what we counted with) and nobody finished it first - atomic,
                # like commit_nodes, which refuses a finished run: tasks are
                # either added before the run finishes or not at all.
                if not await self.redis.eval(
                        _FINISH_LUA, 1, default_sharding.get_workflow_key("state", workflow_id).encode(),
                        final, str(total), ",".join(TERMINAL_WORKFLOW_STATUSES)):
                    logger.info(f"Workflow {workflow_id}: not finished - tasks were added or it finished meanwhile")
                    return
                logger.info(f"Workflow {workflow_id} {final} (completed={completed}, skipped={skipped_count}, "
                            f"blocked={blocked_count}, failed={failed_count})")

                # Find the maximum completed_at timestamp from all tasks to use as workflow completion time
                # This ensures the workflow completed_at is never before any task completed_at
                workflow_completed_at = None
                try:
                    # All task ids of this workflow
                    task_ids = await run_graph.task_ids(self.redis, workflow_id)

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
                await mark_finished(self.redis, workflow_id)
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
                        b"scheduled_tasks": b"0",
                        b"waiting_tasks": b"0",
                        b"pending_tasks": b"0"   # All tasks done
                    }
                )

                # Emit workflow completion event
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

    async def _task_keys(self, workflow_id: str) -> Dict[str, str]:
        """{user task id: internal task id} for a workflow."""
        return await run_graph.task_keys(self.redis, workflow_id)

    async def resolve_task_parameters(self, task: Dict, workflow_id: str) -> Dict:
        """Resolve ${...} references and inject dependency results as `inputs`
        (core/resolution.py - the API reconstructs recorded inputs with it)."""
        return await resolve_task_parameters(self.redis, task, workflow_id)

    async def _resolve_without_running(self, workflow_id: str, task_id: str, outcome: str,
                                       dependency_graph: Optional[Dict[str, List[str]]] = None) -> None:
        """A task was skipped/blocked instead of run (its status recorded by the
        validation check): record it, then decide its dependents by their join
        rules - with the default rule they are skipped/blocked too, as before;
        a merge or a quorum may run."""
        await self._mark_resolved(workflow_id, task_id, outcome)
        ready = await self._evaluate_dependents(workflow_id, task_id)
        await self._dispatch(workflow_id, ready, triggered_by=task_id)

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
        # The run's tasks (to check the dependencies' protocols)
        graph = await run_graph.load(self.redis, workflow_id)
        if not graph:
            return None

        # Check each dependency
        for dep_id in dependencies:
            # Find the dependency task in workflow
            dep_task = graph.task(dep_id)

            if not dep_task:
                continue
            # messages name the validation as the author wrote it (they showed the internal UUID)
            dep_name = dep_task.get('key') or dep_task.get('name') or dep_id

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
                            logger.info(f"Validation '{dep_name}' returned valid=false, skipping {task_id}")

                            # Emit task skipped event
                            await self.event_store.store_event(
                                event_type=EventType.TASK_SKIPPED,
                                workflow_id=workflow_id,
                                task_id=task_id,
                                level=EventLevel.IMPORTANT,
                                data={
                                    'reason': f"Validation '{dep_name}' returned false",
                                    'validation_task': dep_id,
                                    'on_failure': on_failure
                                }
                            )

                            # Mark as skipped in status
                            await self.redis.hset(
                                default_sharding.get_task_key(task_id, workflow_id).encode(),
                                mapping={
                                    b"status": b"skipped",
                                    b"skipped_reason": f"Validation '{dep_name}' failed".encode(),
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
                            logger.info(f"Validation '{dep_name}' returned valid=false, failing {task_id}")
                            # Mark task as failed
                            await self.redis.hset(
                                default_sharding.get_task_key(task_id, workflow_id).encode(),
                                mapping={
                                    b"status": b"failed",
                                    b"error": f"Validation '{dep_name}' failed".encode(),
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
                                    b"error": f"Validation '{dep_name}' failed".encode(),
                                    b"error_type": b"ValidationError",  # not retried
                                    b"timestamp": datetime.utcnow().isoformat().encode()
                                }
                            )
                            return "failed"

                        elif on_failure == 'block':
                            logger.info(f"Validation '{dep_name}' returned valid=false, blocking {task_id}")

                            # Emit task blocked event (using CANCELLED as closest match)
                            await self.event_store.store_event(
                                event_type=EventType.TASK_CANCELLED,  # No TASK_BLOCKED yet
                                workflow_id=workflow_id,
                                task_id=task_id,
                                level=EventLevel.IMPORTANT,
                                data={
                                    'reason': f"Blocked by validation '{dep_name}'",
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
                                    b"blocked_reason": f"Validation '{dep_name}' failed".encode(),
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
                                    b"reason": f"Validation '{dep_name}' failed".encode(),
                                    b"timestamp": datetime.utcnow().isoformat().encode()
                                }
                            )
                            return "blocked"

                    # A gate (validation/gate) is valid and names the tasks to skip
                    # (`control.skip_tasks`, by the names the author wrote) - it was
                    # checked only for invalid results, so a gate never skipped anything
                    control = result_data.get('control') or {}
                    skip_tasks = set(control.get('skip_tasks') or [])
                    current_task = graph.task(task_id) or {}
                    names = {current_task.get('key'), current_task.get('name'), task_id}
                    if result_data.get('valid', False) and names & skip_tasks:
                        logger.info(f"Gate '{dep_name}' skips {current_task.get('key') or task_id}")
                        await self.event_store.store_event(
                            event_type=EventType.TASK_SKIPPED,
                            workflow_id=workflow_id,
                            task_id=task_id,
                            level=EventLevel.IMPORTANT,
                            data={'reason': f"Skipped by gate '{dep_name}'", 'validation_task': dep_id},
                        )
                        await self.redis.hset(
                            default_sharding.get_task_key(task_id, workflow_id).encode(),
                            mapping={
                                b"status": b"skipped",
                                b"skipped_reason": f"Skipped by gate '{dep_name}'".encode(),
                                b"skipped_at": datetime.utcnow().isoformat().encode()
                            }
                        )
                        await self.redis.sadd(
                            default_sharding.get_workflow_key("tasks:skipped", workflow_id).encode(),
                            task_id.encode()
                        )
                        return "skipped"

        return None

    async def request_cancel(self, workflow_id: str, task_id: str, reason: str) -> None:
        """Cancel one task: its status first (workers stop a running task within
        a second, a dispatched one never starts), then this worker decides what
        follows (task:cancelled -> handle_task_cancellation)."""
        task_key = default_sharding.get_task_key(task_id, workflow_id).encode()
        await self.redis.hset(task_key, mapping={b"status": b"cancelled", b"cancelled_reason": reason.encode(),
                                                 b"workflow_id": workflow_id.encode()})
        await self.redis.hsetnx(task_key, b"cancelled_at", datetime.utcnow().isoformat().encode())
        await self.redis.xadd(
            default_sharding.get_stream_key("task:cancelled", workflow_id).encode(),
            {b"task_id": task_id.encode(), b"workflow_id": workflow_id.encode(),
             b"reason": reason.encode(), b"timestamp": datetime.utcnow().isoformat().encode()})

    async def handle_task_cancellation(self, workflow_id: str, data: Dict):
        """A task was cancelled (the API, cancel_remaining, a cancelled run, or a
        worker confirming it did not start it).

        The task only - the run continues: its dependents are decided by their
        join rules (cancelled too by default), and the run ends `cancelled` once
        the rest has finished - unless the cancel was absorbed (every dependent
        tolerates it, or an optional task without dependents). Before join rules
        a cancelled task cancelled its whole run.
        """
        task_id = data.get('task_id')
        if not task_id:
            logger.error("Missing task_id in cancellation message")
            return
        reason = data.get('reason') or 'user_requested'
        reason = reason.decode() if isinstance(reason, bytes) else str(reason)
        key = lambda name: default_sharding.get_workflow_key(name, workflow_id).encode()
        task_key = default_sharding.get_task_key(task_id, workflow_id).encode()

        # Decided and counted in one step (_CANCEL): it finished before the cancel
        # was processed - it keeps that outcome (the API set "cancelled" already:
        # the real status is put back); else marked and counted once
        outcomes = sorted(TASK_FINAL - {"cancelled"})
        counter = run_progress.dispatch_counter(await run_graph.task(self.redis, workflow_id, task_id))
        decided = await self.redis.eval(
            _CANCEL, 5 + len(outcomes),
            key("tasks:cancelled"), task_key, key("state"), key("tasks:running"), key("tasks:failure_counted"),
            *[key(f"tasks:{o}") for o in outcomes],
            task_id.encode(), reason.encode(), datetime.utcnow().isoformat().encode(), workflow_id.encode(),
            counter.encode() if isinstance(counter, str) else counter,
            ",".join(sorted(TERMINAL_WORKFLOW_STATUSES)).encode(), *[o.encode() for o in outcomes])
        decided = decided.decode() if isinstance(decided, bytes) else decided
        if decided.startswith("was:"):
            logger.info(f"Task {task_id} was {decided[4:]} before its cancel was processed - stays {decided[4:]}")
            return

        if decided != "again":
            # In the run's events like every other task outcome (a cancel by the
            # API or of the whole run used to leave none)
            await self.event_store.store_event(
                event_type=EventType.TASK_CANCELLED,
                workflow_id=workflow_id,
                task_id=task_id,
                level=EventLevel.IMPORTANT,
                data={'reason': reason, 'status': 'cancelled'},
            )

        # Part of a cancelled (or otherwise finished) run: marking it is all
        if decided == "finished" or await is_workflow_finished(self.redis, workflow_id):
            return
        logger.info(f"Task {task_id} cancelled ({reason}) - workflow {workflow_id} continues"
                    + (" (counted before - deciding what follows again)" if decided == "again" else ""))

        if await self._absorbed(workflow_id, task_id):
            await self.redis.sadd(key(run_progress.ABSORBED), task_id.encode())
        ready = await self._evaluate_dependents(workflow_id, task_id)
        await self._dispatch(workflow_id, ready, triggered_by=task_id)
        await self.check_workflow_completion(workflow_id)
        await self.check_workflow_status_transition(workflow_id)

    async def handle_workflow_cancellation(self, workflow_id: str, data: Dict):
        """Handle workflow cancellation - cancel all non-terminal tasks"""
        logger.info(f"Processing workflow cancellation: {workflow_id}")

        # The run's tasks
        task_ids = await run_graph.task_ids(self.redis, workflow_id)

        cancelled_count = 0
        for task_id_bytes in task_ids:
            task_id = task_id_bytes.decode() if isinstance(task_id_bytes, bytes) else task_id_bytes
            task_key = default_sharding.get_task_key(task_id, workflow_id)

            # Check current status
            current_status = await self.redis.hget(task_key.encode(), b"status")

            # Only cancel non-terminal tasks
            if not current_status or current_status.decode() not in TASK_FINAL:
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

        # Workflow status (in the workflow state - this used to go to a legacy
        # workflow:status key nothing reads; a cancel via the API sets it already)
        await mark_finished(self.redis, workflow_id, status="cancelled")
        await self.redis.hset(
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            mapping={
                b"status": b"cancelled",
                b"cancelled_reason": str(data.get('reason') or 'user_requested').encode(),
            }
        )
        await self.redis.hsetnx(default_sharding.get_workflow_key("state", workflow_id).encode(),
                                b"cancelled_at", datetime.utcnow().isoformat().encode())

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
