"""
Task Execution Worker with Handler Architecture

Simplified task execution using handler system.
Maintains clustering and sharding while enabling type-specific scaling.
"""

import asyncio
import os
import json
import logging
import time
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime

from .base import BaseWorker, WorkerConfig
from ..core.sharding import default_sharding
from ..core import run_guard
from ..core.run_guard import RUN_CLOSED
from ..core.signals import deliver as deliver_signal
from ..core.pause import park as park_task
from ..core.models import Task, TaskResult, TaskStatus
from ..core.config_manager import load_config
from ..core.blobs import ValueTooLarge, contains_ref, materialize, store_value
from ..core import json_answer
from ..core import handler_defaults
from ..core import files as run_files
from ..core.task_record import (CURRENT_EXECUTION, discard_attempt, finish_attempt, get_attempts,
                                note_attempt, start_attempt)
from ..core.timers import schedule_timer
from ..core.workflow_state import is_workflow_finished
# Retry is now handled by RetryWorker - no local retry imports needed
from ..core.events import EventType
from ..core.event_store import EventStore, EventLevel
from ..handlers import handler_loader, HandlerRegistry

logger = logging.getLogger(__name__)

# KEYS: the task's state hash, the run's task:completed stream. ARGV: n, then n
# field/value pairs for the task, then the stream message's field/value pairs.
# 1: written and announced; 0: the task had completed already, or was cancelled
# while it ran (the cancel stands - its handler is being stopped) - nothing written.
_COMPLETE = RUN_CLOSED + """
if run_closed(KEYS[3]) then return -3 end
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'completed' or status == 'cancelled' then return 0 end
if ARGV[1] ~= '' then
  local current = redis.call('HGET', KEYS[1], 'execution_id')
  if (current and current ~= ARGV[1]) or redis.call('HGET', KEYS[1], 'lost_execution_id') == ARGV[1] then
    return -1
  end
end
local n = tonumber(ARGV[2])
redis.call('HSET', KEYS[1], unpack(ARGV, 3, 2 + 2 * n))
redis.call('XADD', KEYS[2], '*', unpack(ARGV, 3 + 2 * n))
return 1
"""
# ARGV[1]: the attempt that completed ("" unknown) - a result of an attempt that
# was handed on (declared lost, or started again elsewhere) is not accepted: a
# worker frozen past its heartbeat whose handler had finished meanwhile
# completed the task with it (adversarial audit E03). -1: given away.

# KEYS: the task's state hash. ARGV: field/value pairs. Marks the task running -
# unless it completed or was cancelled since it was checked: between that check
# and this write another copy of the task (a redelivery) may have finished, or a
# cancel arrived; an unconditional write turned it back to running, and its
# result was overwritten and announced a second time (audit 0.5.6, E2).
# Returns the status that stopped it, or "" when written.
_START = RUN_CLOSED + """
local closed = run_closed(KEYS[2])
if closed then return closed end
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'completed' or status == 'cancelled' then return status end
redis.call('HSET', KEYS[1], unpack(ARGV))
return ''
"""


# A signal task's registration as waiting, in one step: its waiter sets, its
# status and the SignalWorker's metadata - not for a run that is gone or
# archived, and not for a task that ended while its handler ran (cancelled,
# completed): set back to waiting it lost the cancel and waited forever
# (adversarial audit E04). KEYS: run state, task, metadata, then the waiter sets.
# ARGV: task id, n status pairs (count), the pairs, then the metadata pairs.
_REGISTER_WAIT = RUN_CLOSED + """
local closed = run_closed(KEYS[1])
if closed then return closed end
local status = redis.call('HGET', KEYS[2], 'status')
if status == 'completed' or status == 'cancelled' or status == 'failed' or status == 'skipped'
   or status == 'blocked' then return status end
for i = 4, #KEYS do redis.call('SADD', KEYS[i], ARGV[1]) end
local n = tonumber(ARGV[2])
redis.call('HSET', KEYS[2], unpack(ARGV, 3, 2 + 2 * n))
redis.call('HSET', KEYS[3], unpack(ARGV, 3 + 2 * n))
return ''
"""


class AttemptGivenAway(Exception):
    """The running attempt is no longer this worker's (declared lost, or the
    task started again elsewhere) - stop it, report nothing."""


class TaskExecutionWorker(BaseWorker):
    """
    Task execution worker using handler architecture.

    Features:
    - Handler-based execution (not providers)
    - Type-specific worker specialization
    - Maintains sharding and clustering
    - Direct execution without abstraction layers
    """

    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        # execution id -> (the parameters as given, protocol): the attempt's input
        # fingerprint once its files are known (docs/design/evidence.md)
        self._attempt_inputs: Dict[str, Tuple[Dict[str, Any], str]] = {}

        # Get enabled task types from config
        # Use the proper dataclass attribute
        self.enabled_types = config.enabled_task_types if hasattr(config, 'enabled_task_types') else ['all']
        self.enabled_types = self.enabled_types or ['all']
        if 'all' not in self.enabled_types:
            # Tasks are not routed by type: every task execution worker reads the same
            # queue. A worker with only some handlers takes the other tasks too - and
            # fails them ("No handler available").
            logger.warning(
                f"enabled_task_types {self.enabled_types}: this worker loads only these handlers, "
                f"but tasks are not routed by type - it will fail tasks of other types it takes "
                f"from the queue. Remove enabled_task_types (docs/configuration.md).")

        # Load signal registry TTL from global config once (not on every signal emission)
        global_config = load_config()
        self.signal_registry_ttl = global_config.get('handlers', {}).get('signal', {}).get('config', {}).get('signal_registry_ttl', 3600)

        # Initialize handlers
        self.handlers = {}
        self.protocol_to_handler = {}
        self._init_handlers()

    def _init_handlers(self):
        """Initialize handlers based on enabled task types"""
        # Get all handler capabilities
        capabilities = handler_loader.get_all_capabilities()
        registry = handler_loader.get_registry()

        # Build type to handler mapping
        type_to_handler = {}
        for protocol, caps in capabilities.items():
            handler_class = registry.get_handler(protocol)
            if handler_class:
                # Map task types to handler
                for task_type in caps.get('task_types', []):
                    type_to_handler[task_type] = (protocol, handler_class)
                # Map protocol to handler
                self.protocol_to_handler[protocol] = handler_class

        # Get handler configs - with backward compatibility
        handler_configs = {}
        if hasattr(self.config, 'handler_configs'):
            # New WorkerConfig with handler_configs attribute
            handler_configs = self.config.handler_configs
        elif hasattr(self.config, 'get_handler_config'):
            # Has the method but need to extract all configs
            handler_configs = getattr(self.config, 'handler_configs', {})
        elif hasattr(self.config, '__dict__') and 'handler_configs' in self.config.__dict__:
            # Old style - handler_configs in __dict__
            handler_configs = self.config.__dict__.get('handler_configs', {})

        # Log what we found
        if handler_configs:
            logger.info(f"Found handler configurations for: {list(handler_configs.keys())}")
        else:
            logger.info("No handler configurations found, using defaults")

        # Initialize handlers based on enabled types
        if 'all' in self.enabled_types:
            # Load all handlers
            for protocol, handler_class in self.protocol_to_handler.items():
                # Get handler-specific config if available
                handler_config = handler_configs.get(protocol, {})

                # Add worker metadata to handler config
                if hasattr(self.config, 'worker_id'):
                    handler_config['worker_id'] = self.config.worker_id

                handler_instance = handler_class(config=handler_config)
                self.handlers[protocol] = handler_instance
                logger.info(f"Loaded handler for protocol {protocol}: {handler_class.__name__} (ID: {handler_instance.handler_id[:8]})")
                if handler_config:
                    logger.info(f"  Handler config keys: {list(handler_config.keys())}")
        else:
            # Load only specified types
            loaded_protocols = set()
            for task_type in self.enabled_types:
                if task_type in type_to_handler:
                    protocol, handler_class = type_to_handler[task_type]
                    if protocol not in loaded_protocols:
                        handler_config = handler_configs.get(protocol, {})

                        # Add worker metadata to handler config
                        if hasattr(self.config, 'worker_id'):
                            handler_config['worker_id'] = self.config.worker_id

                        handler_instance = handler_class(config=handler_config)
                        self.handlers[protocol] = handler_instance
                        loaded_protocols.add(protocol)
                        logger.info(f"Loaded handler for type {task_type} -> protocol {protocol} (ID: {handler_instance.handler_id[:8]})")
                        if handler_config:
                            logger.info(f"  Handler config keys: {list(handler_config.keys())}")

        logger.info(f"Worker initialized with {len(self.handlers)} handlers: {list(self.handlers.keys())}")

    async def on_initialize(self):
        """Initialize worker resources"""
        # Initialize event store
        self.event_store = EventStore(self.redis, config={
            'max_events_per_workflow': 10000,
            'event_ttl_seconds': 86400 * 30  # 30 days
        })

        # files of runs must land where the API can read them (core/files.py)
        try:
            warning = run_files.not_shared_warning(
                [str(n.get("host", "")) for n in self.redis.config.cluster_nodes])
            if warning:
                logger.warning(warning)
        except Exception as e:
            logger.debug(f"file store check skipped: {e}")

        logger.info(f"TaskExecutionWorker initialized with enabled types: {self.enabled_types}")
        logger.info(f"Available handlers: {list(self.handlers.keys())}")

        # Handlers that coordinate across workers (a shared rate limit) get Redis
        for handler in self.handlers.values():
            if hasattr(handler, 'attach_redis'):
                handler.attach_redis(self.redis)

        # Initialize handlers that support async initialization
        for protocol, handler in self.handlers.items():
            if hasattr(handler, 'async_init'):
                try:
                    await handler.async_init()
                    logger.info(f"Async initialization completed for handler {protocol}")
                except Exception as e:
                    logger.warning(f"Failed to async initialize handler {protocol}: {e}")

        # Register handlers in Redis
        await self._register_handlers()

    async def _register_handlers(self):
        """Register handler metadata in Redis"""
        import socket

        for protocol, handler in self.handlers.items():
            handler_info = handler.get_handler_info()
            handler_info['worker_id'] = self.config.worker_id
            handler_info['worker_instance_url'] = socket.gethostname()

            # Add provider URL if available
            if hasattr(handler, 'base_url'):
                handler_info['provider_url'] = handler.base_url

            # Store handler metadata
            handler_key = f"handler:registry:{handler.handler_id}"
            await self.redis.hset(
                handler_key.encode(),
                mapping={k.encode(): json.dumps(v).encode() if isinstance(v, dict) else str(v).encode()
                         for k, v in handler_info.items()}
            )

            # Set expiry to keep registry clean (24 hours)
            await self.redis.expire(handler_key.encode(), 86400)

            logger.info(f"Registered handler {handler.handler_id[:8]} for protocol {protocol}")
            # what of its configuration decides results - a replay compares it
            # with what a task applied (core/handler_defaults.py)
            try:
                await handler_defaults.publish(self.redis, protocol, handler.replay_defaults(),
                                               worker_id=self.config.worker_id)
            except Exception as e:
                logger.warning(f"Could not publish the defaults of {protocol}: {e}")

    def get_base_streams(self) -> List[str]:
        """Subscribe to sharded task:ready streams"""
        return ["task:ready"]

    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        """Process a task execution request

        Returns:
            True if task was processed successfully
            False if task failed and should be retried
        """
        workflow_id = data.get('workflow_id')
        task_id = data.get('task_id')

        if not workflow_id or not task_id:
            logger.error(f"Missing workflow_id or task_id in message {message_id}")
            # This is a malformed message, don't retry
            return True  # ACK it to remove from stream

        logger.info(f"Processing task {task_id} from workflow {workflow_id}")

        # DEBUG: the run's event store records the start (task:started) - an INFO
        # line per task start and completion was most of the log volume
        await self.log_worker_debug(
            "task_execution_started",
            f"Starting execution of task {task_id}",
            workflow_id=workflow_id,
            task_id=task_id,
            sample_rate=1.0,              # every one: a task's logs show its start (kept 6 h)
            stream=stream
        )

        try:
            # Nothing may run for a finished workflow (failed, cancelled, completed)
            if await is_workflow_finished(self.redis, workflow_id):
                logger.info(f"Skipping task {task_id}: workflow {workflow_id} already finished")
                return True

            # Check if task has been cancelled before starting execution
            state_key = default_sharding.get_task_key(task_id, workflow_id)
            task_state = await self.redis.hgetall(state_key.encode())

            if task_state:
                current_status = task_state.get(b"status", b"").decode()
                if current_status == "completed":
                    # Redelivered after the result was already stored (e.g. the
                    # worker died between storing the result and ACKing): don't
                    # run it again - but send its completion again. The result
                    # is stored before task:completed is sent; a worker that
                    # died in between left a completed task whose completion
                    # nobody heard: its dependents never started, the run
                    # failed as a zombie. The DependencyWorker counts a
                    # completion once (tasks:completed), so a second one is
                    # harmless.
                    logger.info(f"Task {task_id} already completed - sending its completion again, not running it")
                    await self.redis.xadd(
                        default_sharding.get_stream_key("task:completed", workflow_id).encode(),
                        {
                            b"workflow_id": workflow_id.encode(),
                            b"task_id": task_id.encode(),
                            b"result": task_state.get(b"result") or b"null",
                            b"timestamp": datetime.utcnow().isoformat().encode(),
                            b"worker_id": self.config.worker_id.encode(),
                            b"redelivered": b"1",
                        }
                    )
                    return True
                if current_status == "cancelled":
                    logger.info(f"Task {task_id} was cancelled, skipping execution")
                    # Emit cancellation confirmation event
                    await self.redis.xadd(
                        default_sharding.get_stream_key("task:cancelled", workflow_id).encode(),
                        {
                            b"task_id": task_id.encode(),
                            b"workflow_id": workflow_id.encode(),
                            b"reason": b"cancelled_before_execution",
                            b"timestamp": datetime.utcnow().isoformat().encode()
                        }
                    )
                    return True  # ACK the message, task won't be retried

            # The run is paused (core/pause.py): park the task - sent again on resume
            if await park_task(self.redis, workflow_id, task_id, data):
                logger.info(f"Task {task_id} parked: workflow {workflow_id} is paused")
                return True

            # Get task data
            task_data = data.get('task')
            if isinstance(task_data, str):
                task_data = json.loads(task_data)

            # Create Task object from data
            task = Task(**task_data)
            task.workflow_id = task.workflow_id or workflow_id      # handlers may mark it (queued)

            # Check if we handle this protocol
            if task.protocol not in self.handlers:
                # Check if we handle the task type (for backward compatibility)
                task_type = task_data.get('type') or task_data.get('task_type')
                can_handle = False

                # Check if any of our handlers support this task type
                for protocol, handler in self.handlers.items():
                    caps = handler.get_capabilities()
                    if task_type in caps.get('task_types', []):
                        can_handle = True
                        task.protocol = protocol  # Update protocol
                        break

                if not can_handle:
                    # No handler for this protocol - this is a configuration issue
                    logger.error(
                        f"No handler for protocol '{task.protocol}' in task {task_id}. "
                        f"This worker has handlers for: {list(self.handlers.keys())}"
                    )

                    # Mark task as failed due to no handler
                    if await run_guard.write(self.redis, workflow_id, [run_guard.hset(
                            default_sharding.get_task_key(task_id, workflow_id), {
                                b"status": b"failed",
                                b"error": f"No handler available for protocol {task.protocol}".encode(),
                                b"failed_at": datetime.utcnow().isoformat().encode(),
                                b"failed_by": self.config.worker_id.encode(),
                                b"workflow_id": workflow_id.encode()})]):
                        return True                  # the run is gone or archived

                    # Emit to task:failed stream
                    await self.redis.xadd(
                        default_sharding.get_stream_key("task:failed", workflow_id).encode(),
                        {
                            b"workflow_id": workflow_id.encode(),
                            b"task_id": task_id.encode(),
                            b"error": f"No handler for protocol {task.protocol}".encode(),
                            # configuration problem - the RetryWorker must not retry it
                            b"error_type": b"ConfigurationError",
                            b"worker_id": self.config.worker_id.encode(),
                            b"timestamp": datetime.utcnow().isoformat().encode()
                        }
                    )

                    # Don't retry - this is a permanent failure (unretryable error per CLAUDE.md)
                    return True  # ACK to prevent retry

            # Get handler
            handler = self.handlers[task.protocol]

            # The input as the handler is given it, hashed before anything is
            # added or loaded (blob references stay references, by digest) - the
            # attempt's recorded input fingerprint (docs/design/evidence.md)
            from ..core import fingerprint as input_fingerprint
            evidence_params = json.loads(json.dumps(task.params or {}, default=str))
            # Handlers see real values: replace blob references (large upstream
            # results) in the parameters with their content
            if contains_ref(task.params):
                task.params = await materialize(self.redis, task.params)

            # Generate execution ID for tracking
            import uuid
            execution_id = f"exec_{uuid.uuid4().hex[:12]}"

            # Store execution metadata - and mark the task as running while its
            # handler executes (it used to keep its previous status: none on the
            # first attempt, "pending" on a retry)
            now = datetime.utcnow().isoformat().encode()
            stopped = await self.redis.eval(
                _START, 2, default_sharding.get_task_key(task_id, workflow_id).encode(),
                default_sharding.get_workflow_key("state", workflow_id).encode(),
                b"status", b"running", b"started_at", now, b"execution_id", execution_id.encode(),
                b"executed_at", now, b"handler_id", handler.handler_id.encode(),
                b"worker_id", self.config.worker_id.encode(), b"workflow_id", workflow_id.encode())
            if stopped in (b"gone", b"archived", "gone", "archived"):
                await run_guard.refused(self.redis, "task_start", workflow_id,
                                        stopped.decode() if isinstance(stopped, bytes) else stopped)
                return True                  # the run is gone or archived: nothing to run, nothing written
            if stopped:
                # completed by another copy (it announced itself) or cancelled
                # (the cancel is handled where it was made): nothing to run
                logger.info(f"Task {task_id} is {stopped.decode() if isinstance(stopped, bytes) else stopped} "
                            f"- not running it")
                return True

            # Record the attempt (its input can be reconstructed: core/task_record.py),
            # with the fingerprint of the parameters - the files it reads are added
            # once they are resolved (_execute_with_outputs)
            self._attempt_inputs[execution_id] = (evidence_params, task.protocol)
            # the handler settings it runs with that it did not set itself (a
            # default model, the Python mode): inputs too, compared by a replay
            try:
                defaults = handler_defaults.applied(handler.replay_defaults(), task.params)
            except Exception as e:
                logger.warning(f"Task {task_id}: its handler defaults are not recorded: {e}")
            else:
                await run_guard.write(self.redis, workflow_id, [(
                    "HSET", default_sharding.get_task_key(task_id, workflow_id),
                    handler_defaults.FIELD, handler_defaults.encode(defaults))])
            await start_attempt(self.redis, workflow_id, task_id, self.config.worker_id, execution_id,
                                input_fingerprint=input_fingerprint.fingerprint(evidence_params, task.protocol))

            # Emit task started event
            await self.event_store.store_event(
                event_type=EventType.TASK_STARTED,
                workflow_id=workflow_id,
                task_id=task_id,
                level=EventLevel.CRITICAL,
                data={
                    'protocol': task.protocol,
                    'handler_id': handler.handler_id,
                    'worker_id': self.config.worker_id,
                    'execution_id': execution_id,
                    'has_dependencies': bool(task.dependencies)
                }
            )

            # Execute task
            logger.info(f"Executing task {task_id} with handler {handler.__class__.__name__}")

            # Log DEBUG: Handler selected
            await self.log_worker_debug(
                "handler_selected",
                f"Using handler {handler.__class__.__name__}",
                workflow_id=workflow_id,
                task_id=task_id,
                handler_type=handler.__class__.__name__,
                protocol=task.protocol
            )

            start_time = datetime.utcnow()
            unresolved = task_data.get('unresolved')
            if unresolved:
                # A reference could not be resolved (core/resolution.py): fail the
                # task instead of running it with "${...}" text as its input
                result = handler.create_result(
                    task=task, status=TaskStatus.FAILED,
                    error="[TASK_PARAMETER_ERROR] Cannot resolve " + "; ".join(unresolved))
            else:
                try:
                    result = await self._execute_with_outputs(handler, task, task_id, workflow_id, execution_id)
                except AttemptGivenAway:
                    # recorded as lost by the reconciliation, retried elsewhere:
                    # stopped instead of running on next to the retry
                    logger.warning(f"Task {task_id}: attempt {execution_id} was given away while this worker "
                                   f"was not heard from (frozen?) - stopped; the task runs on elsewhere")
                    return True
                if result is None:
                    # cancelled while it ran: stopped, recorded, nothing to report
                    logger.info(f"Task {task_id} was cancelled while running - stopped")
                    await finish_attempt(self.redis, workflow_id, task_id, "cancelled")
                    return True
            duration = (datetime.utcnow() - start_time).total_seconds()

            # WARNING: Slow execution
            if duration > 30:
                await self.log_worker_warning(
                    "slow_task_execution",
                    f"Task {task_id} took {duration:.2f}s to execute",
                    workflow_id=workflow_id,
                    task_id=task_id,
                    duration=duration,
                    handler_type=handler.__class__.__name__
                )

            # Handle result based on status
            success = await self.handle_execution_result(
                task_id, workflow_id, task.protocol, result, task_payload=data.get('task')
            )

            return success

        except Exception as e:
            logger.error(f"Task execution failed for {task_id}: {e}", exc_info=True)
            await self.handle_task_failure(task_id, workflow_id, str(e),
                                           task_payload=data.get('task'))
            # The failure is recorded and sent to the RetryWorker, which owns task
            # retries. ACK the message - redelivering it as well would run (and
            # retry) the task twice.
            return True

    # How often a running task checks whether it was cancelled (one HGET each)
    CANCEL_POLL_SECONDS = 1.0

    async def _was_cancelled(self, task_id: str, workflow_id: str) -> bool:
        """The task, or its whole run, was cancelled. (A run that *failed* lets
        its running tasks finish - a resume relies on their results.)"""
        status = await self.redis.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
        if status is not None and status.decode() == "cancelled":
            return True
        state = await self.redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"status")
        return state is not None and state.decode() == "cancelled"

    async def _stop_reason(self, task_id: str, workflow_id: str, execution_id: Optional[str] = None) -> Optional[str]:
        """Why the running attempt should stop: "cancelled" (_was_cancelled);
        "given_away" - the attempt is no longer this one's: declared lost, or
        another attempt started (this worker was frozen - stopped by a signal -
        long enough for its registry entry to expire, and was resumed); None: go on."""
        if await self._was_cancelled(task_id, workflow_id):
            return "cancelled"
        if execution_id:
            current, lost = await self.redis.hmget(
                default_sharding.get_task_key(task_id, workflow_id).encode(), [b"execution_id", b"lost_execution_id"])
            mine = execution_id.encode()
            if lost == mine or (current is not None and current != mine):
                return "given_away"
        return None

    async def _execute_cancellable(self, handler, task, task_id: str, workflow_id: str,
                                   execution_id: Optional[str] = None):
        """Run the handler; stop it if the task or its run gets cancelled, or
        the attempt was given away (AttemptGivenAway).

        Returns the handler's result, or None if it was cancelled (python and
        shell handlers kill their process then, as on a timeout). A cancel used
        to be ignored: the task finished and its run completed.
        """
        run = asyncio.ensure_future(handler.execute(task))
        try:
            while True:
                done, _ = await asyncio.wait({run}, timeout=self.CANCEL_POLL_SECONDS)
                if done:
                    return run.result()
                try:
                    reason = await self._stop_reason(task_id, workflow_id, execution_id)
                except Exception as e:          # Redis unreachable for a moment: ask again
                    self.logger.warning(f"Cancel check for task {task_id} failed, the task keeps running: {e}")
                    reason = None
                if reason:
                    run.cancel()
                    try:
                        await run
                    except BaseException:       # CancelledError or the handler's own error
                        pass
                    if reason == "given_away":
                        raise AttemptGivenAway(execution_id)
                    return None
        except BaseException:
            # the worker stopping (CancelledError) or anything else ending this
            # wait: the handler never runs on unwatched - it was reported failed
            # and retried while it went on (audit 0.5.6, E6)
            if not run.done():
                run.cancel()
            raise

    async def _execute_with_outputs(self, handler, task, task_id: str, workflow_id: str, execution_id: str):
        """Run the task with an empty output folder (Python, shell, HTTP tasks):
        what is in it when the task completed becomes a file of the run -
        stored by its hash, its records kept with the task (core/files.py).
        A task with `files:` gets the files it reads in an input folder first."""
        import tempfile
        out_dir = in_dir = None
        if isinstance(task.params, dict):
            for reserved in run_files.RESERVED_PARAMS:       # the worker's to set, never the task's
                task.params.pop(reserved, None)
        if task.protocol in run_files.PROTOCOLS:
            out_dir = tempfile.mkdtemp(prefix="gleitzeit-out-")
            os.chmod(out_dir, 0o777)        # a container task runs as another user
            task.params[run_files.OUTPUT_PARAM] = out_dir
        try:
            reads_files = task.protocol in run_files.INPUT_PROTOCOLS and (
                task.params.get(run_files.FILES_PARAM) or task.params.get(run_files.BODY_FILE_PARAM))
            sees_images = task.protocol in run_files.IMAGE_PROTOCOLS and task.params.get(run_files.IMAGES_PARAM)
            if reads_files or sees_images:
                try:
                    inputs = []
                    if reads_files:                  # files: into an input folder
                        in_dir = tempfile.mkdtemp(prefix="gleitzeit-in-")
                        os.chmod(in_dir, 0o755)
                        read = []
                        for param in (run_files.FILES_PARAM, run_files.BODY_FILE_PARAM):
                            if task.params.get(param):
                                found = await run_files.resolve_inputs(self.redis, workflow_id, task_id,
                                                                       task.params[param])
                                if param == run_files.BODY_FILE_PARAM and len(found) != 1:
                                    raise ValueError(f"body_file: {task.params[param]!r} matches {len(found)} "
                                                     f"files - name one")
                                read += [{**r, "for": param} for r in found]
                        inputs += await run_files.materialize(in_dir, read)
                        task.params[run_files.INPUT_RECORDS] = [r for r in inputs if "path" in r]
                        for root, dirs, names in os.walk(in_dir):      # readable for a container's user
                            for n in dirs:
                                os.chmod(os.path.join(root, n), 0o755)
                        task.params[run_files.INPUT_PARAM] = in_dir
                    if sees_images:                  # images: with the prompt
                        seen = await run_files.resolve_inputs(self.redis, workflow_id, task_id,
                                                              task.params[run_files.IMAGES_PARAM])
                        task.params[run_files.IMAGES_INTERNAL] = await run_files.load_images(seen)
                        inputs += seen
                except ValueError as e:              # nothing to read: the definition or the run
                    return handler.create_result(task=task, status=TaskStatus.FAILED,
                                                 error=f"[TASK_PARAMETER_ERROR] {e}",
                                                 metadata={'error_code': 'TASK_PARAMETER_ERROR'})
                except Exception as e:               # the storage - may come back: retried
                    return handler.create_result(task=task, status=TaskStatus.FAILED,
                                                 error=f"[FILE_IO_ERROR] the task's files could not be read: {e}",
                                                 metadata={'error_code': 'FILE_IO_ERROR'})
                await run_guard.write(self.redis, workflow_id, [(
                    "HSET", default_sharding.get_task_key(task_id, workflow_id), b"input_files", json.dumps(
                        [{k: r.get(k) for k in ("task", "name", "sha256", "size", "mime")} for r in inputs]))])
                params_then = self._attempt_inputs.get(execution_id)
                if params_then:                      # the attempt's input: parameters and files read
                    from ..core import fingerprint as input_fingerprint
                    await note_attempt(self.redis, workflow_id, task_id, input_fingerprint=input_fingerprint.fingerprint(
                        params_then[0], params_then[1], input_fingerprint.files_read(inputs)))
            result = await self._execute_checked(handler, task, task_id, workflow_id, execution_id)
            if out_dir and result is not None and result.status == TaskStatus.COMPLETED:
                try:
                    records = await run_files.collect(out_dir)
                    if records:
                        await run_guard.write(self.redis, workflow_id, [(
                            "HSET", default_sharding.get_task_key(task_id, workflow_id), b"files",
                            json.dumps(records))])
                except Exception as e:             # files are kept as well as possible - never the task's failure
                    logger.error(f"Task {task_id}: could not keep its files: {e}", exc_info=True)
            return result
        finally:
            run_files.remove(out_dir)
            run_files.remove(in_dir)
            self._attempt_inputs.pop(execution_id, None)

    async def _attempt_fingerprint(self, workflow_id: str, task_id: str) -> Optional[str]:
        """The input fingerprint the task's latest attempt recorded - a JSON
        retry asks again with the same input (its instructions are Gleitzeit's)."""
        for entry in reversed(await get_attempts(self.redis, workflow_id, task_id)):
            if entry.get("input_fingerprint"):
                return entry["input_fingerprint"]
        return None

    async def _execute_checked(self, handler, task, task_id: str, workflow_id: str, execution_id: str):
        """Run the handler - and, for a task with `extract: json`, find the JSON
        in its answer (core/json_answer.py). An answer without valid JSON is
        asked for again as often as `invalid_json: {retry: n}` allows, each one
        a recorded attempt with its raw answer; then the task fails
        (TASK_RESULT_INVALID - not retried again by the task's own `retry`).
        None if the task was cancelled."""
        retries = json_answer.retries(task.params)
        if retries is None:
            return await self._execute_cancellable(handler, task, task_id, workflow_id, execution_id)
        base = json_answer.without_options(task.params)
        params = base
        for attempt in range(retries + 1):
            task.params = params
            result = await self._execute_cancellable(handler, task, task_id, workflow_id, execution_id)
            if result is None or result.status != TaskStatus.COMPLETED:
                return result
            text = None
            try:
                text = json_answer.text_of(task.method, result.result)
                parsed = json_answer.extract(text)
            except ValueError as e:
                answer = text[:json_answer.ANSWER_KEPT] if text is not None else None
                if attempt < retries:
                    await finish_attempt(self.redis, workflow_id, task_id, "invalid_json",
                                         str(e), answer=answer)
                    await self.log_worker_warning(
                        "invalid_json", f"Task {task_id}: {e} - asking again ({attempt + 1} of {retries})",
                        workflow_id=workflow_id, task_id=task_id)
                    # the same input (the task's): the retry instructions are Gleitzeit's own
                    await start_attempt(self.redis, workflow_id, task_id, self.config.worker_id, execution_id,
                                        input_fingerprint=await self._attempt_fingerprint(workflow_id, task_id))
                    params = json_answer.retry_params(base, str(e))
                    continue
                error = (f"[TASK_RESULT_INVALID] no valid JSON after {attempt + 1} "
                         f"attempt{'s' if attempt else ''}: {e}")
                await finish_attempt(self.redis, workflow_id, task_id, "failed", error, answer=answer)
                return handler.create_result(task=task, status=TaskStatus.FAILED, error=error,
                                             metadata={'error_code': 'TASK_RESULT_INVALID'})
            if isinstance(result.result, dict):
                result.result = {**result.result, 'json': parsed}
            else:
                result.result = {'response': result.result, 'json': parsed}
            return result
        return result

    async def handle_execution_result(
        self,
        task_id: str,
        workflow_id: str,
        protocol: str,
        result: TaskResult,
        task_payload: Optional[str] = None
    ) -> bool:
        """Handle different result statuses from handlers

        Returns:
            True if task processing succeeded (even if task itself failed)
            False if we should retry the task
        """
        # Cancelled meanwhile (between the last check and the result): the
        # result must not overwrite "cancelled" - nor be reported as completed
        if await self._was_cancelled(task_id, workflow_id):
            await finish_attempt(self.redis, workflow_id, task_id, "cancelled")
            return True

        if result.status in (TaskStatus.SCHEDULED, TaskStatus.WAITING):
            # (completions are recorded once the result is stored, failures in
            # handle_task_failure)
            await finish_attempt(self.redis, workflow_id, task_id,
                                 str(getattr(result.status, "value", result.status)))

        if result.status == TaskStatus.COMPLETED:
            # DEBUG: recorded as task:completed in the run's event store
            await self.log_worker_debug(
                "task_execution_completed",
                f"Task {task_id} completed successfully",
                workflow_id=workflow_id,
                task_id=task_id,
                sample_rate=1.0,
                status=result.status,
                duration=result.duration_seconds if hasattr(result, 'duration_seconds') else None
            )

            # Normal completion - pass protocol for handler tracking
            await self.emit_task_completed(task_id, workflow_id, result, protocol)
            return True

        elif result.status == TaskStatus.FAILED:
            # Task failed - but we successfully processed the failure
            # Pass error_type from metadata if available
            error_type = result.metadata.get('error_type', 'Exception') if result.metadata else 'Exception'
            await self.handle_task_failure(
                task_id, workflow_id,
                result.error or "Task execution failed",
                error_type=error_type,
                task_payload=task_payload
            )
            return True  # We handled the failure, don't retry the message

        elif result.status == TaskStatus.SCHEDULED:
            # Timer task - needs TimerWorker to handle
            await self.emit_task_scheduled(task_id, workflow_id, result)
            return True

        elif result.status == TaskStatus.WAITING:
            # Signal task - needs SignalWorker to handle
            await self.emit_task_waiting(task_id, workflow_id, result)
            return True

        else:
            logger.warning(f"Unknown result status: {result.status} for task {task_id}")
            return False  # Unknown status, retry

    @staticmethod
    def _encode_result(value) -> bytes:
        """Store a task result as JSON exactly as returned.

        0, False, "" and [] are real results (they used to be stored as {}).
        Bytes (e.g. a binary HTTP body) are stored as text.
        """
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", errors="replace")
        return json.dumps(value, default=str).encode()

    async def emit_task_completed(
        self,
        task_id: str,
        workflow_id: str,
        result: TaskResult,
        protocol: str = None
    ):
        """Emit task completion event with handler tracking"""
        shard = default_sharding.get_shard(workflow_id)

        # A blob reference is Gleitzeit's own: a result that holds one (made by
        # task code) would be followed by the next task - into another run's
        # values (audit 0.5.6, V5). Refused, not stored.
        if contains_ref(result.result):
            await self.handle_task_failure(
                task_id, workflow_id, "[TASK_RESULT_INVALID] the result holds a blob reference "
                "({'$blob': ..., 'run': ...}) - a name Gleitzeit keeps for its own references",
                error_type="ValidationError")
            return

        # A large result is stored once as a blob; the task hash, the
        # task:completed message and the event carry only the reference
        try:
            stored_result = await store_value(self.redis, workflow_id, result.result)
        except ValueTooLarge as e:
            await self.handle_task_failure(task_id, workflow_id, f"Result too large: {e}",
                                           error_type="ValueTooLarge")
            return
        await finish_attempt(self.redis, workflow_id, task_id, "completed")

        # Emit event for replay
        await self.event_store.store_event(
            event_type=EventType.TASK_COMPLETED,
            workflow_id=workflow_id,
            task_id=task_id,
            level=EventLevel.CRITICAL,
            data={
                'result': stored_result,
                'handler_id': result.handler_id if hasattr(result, 'handler_id') else None,
                'protocol': protocol,
                'worker_id': self.config.worker_id
            }
        )


        # Check if this is a signal send/broadcast task
        if result.metadata and result.metadata.get('emit_signal'):
            signal_action = result.metadata.get('signal_action')
            if signal_action == 'send':
                # Send to specific workflows
                target_workflows = result.metadata.get('target_workflows', [workflow_id])
                for target_wf in target_workflows:
                    await self._emit_signal(
                        sender_workflow_id=workflow_id,
                        signal_name=result.metadata.get('signal_name'),
                        payload=result.metadata.get('payload', {}),
                        target_workflow=target_wf,
                        sender_task_id=task_id
                    )
            elif signal_action == 'broadcast':
                # Deliver to every workflow that is waiting for this signal now
                # (it used to be delivered only to the sending workflow itself)
                name = result.metadata.get('signal_name')
                targets = await self._workflows_waiting_for(name)
                for target_wf in targets:
                    await self._emit_signal(
                        sender_workflow_id=workflow_id,
                        signal_name=name,
                        payload=result.metadata.get('payload', {}),
                        target_workflow=target_wf,
                        sender_task_id=task_id
                    )
                logger.info(f"Broadcast '{name}' from {workflow_id} reached {len(targets)} waiting workflow(s)")

        # Build stream message with handler tracking
        message = {
            b"workflow_id": workflow_id.encode(),
            b"task_id": task_id.encode(),
            b"result": self._encode_result(stored_result),
            b"timestamp": datetime.utcnow().isoformat().encode(),
            # Handler tracking (new fields)
            b"worker_id": self.config.worker_id.encode(),
        }

        # Add handler info if available
        if protocol and protocol in self.handlers:
            handler = self.handlers[protocol]
            message[b"handler_id"] = handler.handler_id.encode()
            message[b"handler_protocol"] = protocol.encode()

            # Add provider URL if handler has it (e.g., Ollama endpoint)
            if hasattr(handler, 'base_url'):
                message[b"provider_url"] = handler.base_url.encode()

            # Add worker instance URL (where this worker is running)
            import socket
            hostname = socket.gethostname()
            message[b"worker_instance_url"] = hostname.encode()

            # Store task-to-handler mapping for quick lookup
            await self.redis.set(
                f"task:handler:{task_id}".encode(),
                handler.handler_id.encode(),
                ex=86400  # 24 hour TTL
            )

        # The task's status and result, and task:completed, in one Lua script
        # (atomic; both keys are in the run's shard, one hash slot): a worker
        # that died between the two left a completed task whose completion
        # nobody heard - its dependents never started. A task that completed
        # already (it ran twice: a redelivery, a lost-task retry) keeps its
        # first result - the one its dependents used - and is not announced
        # again. A redelivered message of a completed task sends its
        # completion again (process_message).
        fields = {
            b"status": TaskStatus.COMPLETED.encode(),
            b"result": self._encode_result(stored_result),
            b"completed_at": datetime.utcnow().isoformat().encode(),
            b"handler_id": result.handler_id.encode() if hasattr(result, 'handler_id') and result.handler_id else b"",
            b"worker_id": self.config.worker_id.encode(),
            b"workflow_id": workflow_id.encode()
        }
        written = await self.redis.eval(
            _COMPLETE, 3,
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            default_sharding.get_stream_key("task:completed", workflow_id).encode(),
            default_sharding.get_workflow_key("state", workflow_id).encode(),
            (CURRENT_EXECUTION.get() or "").encode(),
            len(fields), *[x for kv in fields.items() for x in kv], *[x for kv in message.items() for x in kv])
        if written == -3:
            await run_guard.refused(self.redis, "task_completion", workflow_id, "gone or archived")
            return
        if written == -1:
            logger.warning(f"Task {task_id}: attempt {CURRENT_EXECUTION.get()} was handed on before its result "
                           f"arrived - not accepted; the task's current attempt decides")
            await discard_attempt(self.redis, workflow_id, task_id,
                                  "completed after it was handed on (lost or started again elsewhere) - not counted")
            return
        if not written:
            logger.warning(f"Task {task_id} completed a second time, or after it was cancelled - "
                           f"its first outcome stands")
            await discard_attempt(self.redis, workflow_id, task_id,
                                  "completed after the task had completed or was cancelled - not counted")
            return

        logger.info(f"Task {task_id} completed successfully by handler {message.get(b'handler_id', b'unknown').decode()}")

    async def emit_task_scheduled(
        self,
        task_id: str,
        workflow_id: str,
        result: TaskResult
    ):
        """Register timer - simple metadata only, no buckets/registry"""
        wake_time = result.metadata.get('wake_time', 0)
        shard = default_sharding.get_shard(workflow_id)
        current_time = time.time()
        duration_seconds = wake_time - current_time

        # Update task status
        if await run_guard.write(self.redis, workflow_id, [run_guard.hset(
                default_sharding.get_task_key(task_id, workflow_id), {
                    b"status": TaskStatus.SCHEDULED.encode(),
                    b"wake_time": str(wake_time).encode(),
                    b"timer_type": result.metadata.get('timer_type', 'sleep').encode(),
                    b"scheduled_at": datetime.utcnow().isoformat().encode()})]):
            return                                  # the run is gone or archived: no timer

        # Store the timer, indexed by wake time (the TimerWorker fires it)
        await schedule_timer(self.redis, workflow_id, task_id, wake_time, {
            b"workflow_id": workflow_id.encode(),
            b"task_id": task_id.encode(),
            b"shard": str(shard).encode(),
            b"wake_time": str(wake_time).encode(),
            b"timer_type": result.metadata.get('timer_type', 'sleep').encode(),
            b"created_at": datetime.utcnow().isoformat().encode()
        })

        # Publish timer created event (full audit trail)
        await self.event_store.store_event(
            event_type=EventType.TIMER_CREATED,
            workflow_id=workflow_id,
            task_id=task_id,
            level=EventLevel.INFO,
            data={
                'timer_type': result.metadata.get('timer_type', 'sleep'),
                'wake_time': wake_time,
                'duration_seconds': duration_seconds
            }
        )

        logger.info(
            f"Timer registered for task {task_id}: "
            f"wake_time={wake_time}, duration={duration_seconds:.1f}s"
        )

    async def emit_task_waiting(
        self,
        task_id: str,
        workflow_id: str,
        result: TaskResult
    ):
        """Emit task waiting event for the SignalWorker"""

        shard = default_sharding.get_shard(workflow_id)
        # wait: one name; wait_any / wait_all: a list of names
        signal_names = result.metadata.get('signal_names') or [result.metadata.get('signal_name', '')]
        signal_name = ','.join(signal_names)

        # Register the task in the waiters set of every name it waits for; the
        # SignalWorker matches incoming signals against these sets - before its
        # status says "waiting", so a task shown waiting is one a signal reaches.
        # One guarded write with the status and the metadata: nothing is
        # registered for a run that is gone or archived (criterion R5)
        metadata_key = default_sharding.get_signal_key("metadata", workflow_id, task_id)
        task_fields = {
            b"status": TaskStatus.WAITING.encode(),
            b"signal_type": result.metadata.get('signal_type', 'wait').encode(),
            b"signal_name": signal_name.encode(),
            b"waiting_since": datetime.utcnow().isoformat().encode()}
        meta_fields = {
            b"shard": str(shard).encode(),
            b"signal_name": signal_name.encode(),
            b"signal_names": json.dumps(signal_names).encode(),
            b"signal_type": result.metadata.get('signal_type', 'wait').encode(),
            b"waiting_since": datetime.utcnow().isoformat().encode(),
            b"timeout": str(result.metadata.get('timeout') or 0).encode()}
        keys = [default_sharding.get_workflow_key("state", workflow_id), default_sharding.get_task_key(task_id, workflow_id),
                metadata_key] + [default_sharding.get_signal_key("waiters", workflow_id, n) for n in signal_names]
        stopped = await self.redis.eval(
            _REGISTER_WAIT, len(keys), *keys, task_id, len(task_fields),
            *[x for kv in task_fields.items() for x in kv], *[x for kv in meta_fields.items() for x in kv])
        stopped = stopped.decode() if isinstance(stopped, bytes) else stopped
        if stopped in ("gone", "archived"):
            await run_guard.refused(self.redis, "signal_wait", workflow_id, stopped)
            return
        if stopped:
            logger.info(f"Task {task_id} is {stopped} - not registered as waiting (it ended while its handler ran)")
            return

        # Publish task waiting event
        await self.event_store.store_event(
            event_type=EventType.TASK_WAITING,
            workflow_id=workflow_id,
            task_id=task_id,
            level=EventLevel.INFO,
            data={
                'signal_name': signal_name,
                'signal_type': result.metadata.get('signal_type', 'wait'),
                'timeout': result.metadata.get('timeout')
            }
        )

        # Handle timeout if specified
        timeout = result.metadata.get('timeout')
        if timeout:
            timeout_time = time.time() + timeout
            await self.redis.zadd(
                default_sharding.get_global_key("signal:timeouts").encode(),
                {f"{workflow_id}:{task_id}".encode(): timeout_time}
            )

        # Emit to signal:waiting stream for observability
        await self.redis.xadd(
            default_sharding.get_stream_key("signal:waiting", workflow_id).encode(),
            {
                b"workflow_id": workflow_id.encode(),
                b"task_id": task_id.encode(),
                b"signal_name": signal_name.encode(),
                b"signal_type": result.metadata.get('signal_type', 'wait').encode(),
                b"metadata": json.dumps(result.metadata).encode(),
                b"timestamp": datetime.utcnow().isoformat().encode()
            }
        )

        logger.info(f"Task {task_id} waiting for signal '{signal_name}' in workflow {workflow_id}")

    async def _workflows_waiting_for(self, signal_name: str) -> List[str]:
        """Workflows with a task currently waiting for `signal_name`."""
        marker = ":signal:waiters:"
        suffix = f":{signal_name}"
        found = set()
        async for key in self.redis.scan_iter(match=f"{{shard:*}}{marker}*{suffix}".encode(), count=1000):
            key = key.decode() if isinstance(key, bytes) else key
            if key.endswith(suffix) and marker in key and await self.redis.scard(key.encode()):
                found.add(key.split(marker, 1)[1][:-len(suffix)])
        return sorted(found)

    async def _emit_signal(
        self,
        sender_workflow_id: str,
        signal_name: str,
        payload: Dict[str, Any],
        target_workflow: Optional[str] = None,
        sender_task_id: Optional[str] = None
    ):
        """Emit a signal to the signal processing system - once per sending
        task and target: the signals go out before the task's status is
        written, so a task that runs again (its worker died in between) would
        send them twice; the delivery is idempotent per (run, task)."""
        # Default to sender workflow if no target specified
        if target_workflow is None:
            target_workflow = sender_workflow_id
        # the one delivery (core/signals.py - the API sends from outside with it)
        once = f"{sender_workflow_id}:{sender_task_id}" if sender_task_id else None
        signal_id = await deliver_signal(self.redis, target_workflow, signal_name, payload,
                                         sender=sender_workflow_id, registry_ttl=self.signal_registry_ttl,
                                         once=once)
        if signal_id is None:
            logger.info(f"Signal '{signal_name}' of task {sender_task_id} to {target_workflow} was sent "
                        f"already (the task ran again) - not sent twice")
            return

        # Publish signal sent event
        await self.event_store.store_event(
            event_type=EventType.SIGNAL_SENT,
            workflow_id=sender_workflow_id,
            level=EventLevel.IMPORTANT,
            data={
                'signal_name': signal_name,
                'target_workflow': target_workflow,
                'payload': payload
            }
        )

        if target_workflow == sender_workflow_id:
            logger.info(
                f"Emitted signal '{signal_name}' (ID: {signal_id}) "
                f"within workflow {sender_workflow_id}, registered in global registry"
            )
        else:
            logger.info(
                f"Emitted signal '{signal_name}' (ID: {signal_id}) "
                f"from workflow {sender_workflow_id} to {target_workflow}, registered in global registry"
            )

    async def handle_task_failure(
        self,
        task_id: str,
        workflow_id: str,
        error: str,
        error_type: str = None,
        task_payload: Optional[str] = None
    ):
        """Handle task execution failure - emit to retry worker for centralized handling"""
        if await self._was_cancelled(task_id, workflow_id):
            # a cancelled task stays cancelled (no failure, no retry)
            await finish_attempt(self.redis, workflow_id, task_id, "cancelled")
            return
        logger.error(f"Task {task_id} failed: {error}")
        await finish_attempt(self.redis, workflow_id, task_id, "failed", error)

        # Use provided error_type or extract from error string if possible
        if not error_type:
            error_type = "Exception"  # Default
            if ":" in error:
                # Try to extract error type from format "ErrorType: message"
                potential_type = error.split(":")[0].strip()
                if len(potential_type) < 50:  # Reasonable length for error type
                    error_type = potential_type

        # Log error to Redis via StatelessLogService
        from ..core.stateless_log_service import StatelessLogService
        try:
            await StatelessLogService.log_error(
                redis=self.redis,
                message=f"Task {task_id} execution failed: {error}",
                workflow_id=workflow_id,
                task_id=task_id,
                component="TaskExecutionWorker",
                error_type=error_type,
                stack_trace=None,  # Would need to pass this from the except block
                metadata={
                    'worker_id': self.config.worker_id,
                    'error': error
                }
            )
        except Exception as log_err:
            logger.warning(f"Failed to log error to Redis: {log_err}")

        # Emit task failed event
        await self.event_store.store_event(
            event_type=EventType.TASK_FAILED,
            workflow_id=workflow_id,
            task_id=task_id,
            level=EventLevel.CRITICAL,
            data={
                'error': error,
                'worker_id': self.config.worker_id
            }
        )

        # Emit to retry worker stream for centralized retry handling
        # RetryWorker is now the ONLY retry mechanism
        retry_stream = default_sharding.get_stream_key("task:failed", workflow_id).encode()
        await self.redis.xadd(
            retry_stream,
            {
                b"task_id": task_id.encode(),
                b"workflow_id": workflow_id.encode(),
                b"error": error.encode(),
                b"error_type": error_type.encode(),
                b"worker_id": self.config.worker_id.encode(),
                b"timestamp": datetime.utcnow().isoformat().encode(),
                # which attempt failed: one retry per attempt, and none for an
                # attempt that is not the task's current one (audit E01, E02)
                b"execution_id": (CURRENT_EXECUTION.get() or "").encode(),
                # The exact task message, so a retry runs with the same inputs
                **({b"task": task_payload.encode() if isinstance(task_payload, str) else task_payload}
                   if task_payload else {})
            }
        )

        logger.info(f"Emitted task failure to RetryWorker for {task_id}")

        # IMPORTANT: If RetryWorker is not running, tasks will fail permanently
        # This is intentional - RetryWorker is now a required component

    async def cleanup(self):
        """Cleanup handler resources"""
        for handler in self.handlers.values():
            if hasattr(handler, 'cleanup'):
                await handler.cleanup()
        await super().cleanup()
