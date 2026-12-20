"""
Base worker framework Gleitzeit - Redis Cluster Edition

All workers use Redis Cluster with hash-tag based sharding for workflow locality.
"""

import asyncio
import logging
import os
import signal
import socket
import json
from abc import ABC, abstractmethod
from typing import Dict, Any, Optional, List, Set, Tuple
from dataclasses import dataclass
from datetime import datetime
import uuid

from ..core.redis_cluster import GleitzeitRedisCluster, RedisConfig
from .pending_recovery import PendingRecoveryMixin
from ..core.concurrency import WORKER_SLOT, release_stale
from ..core.logging_mixin import LoggingMixin
from ..core.worker_commands import EXIT_STOPPED
from ..core.worker_registry import register as register_worker, unregister as unregister_worker, stopped_children

logger = logging.getLogger(__name__)


class _WorkerSlot:
    """One of a worker's max_concurrent slots, held by a message while it is processed -
    given back while its task waits for an endpoint slot (core/concurrency.py), so the
    worker runs other tasks meanwhile; taken again before the task runs."""

    def __init__(self, worker: "BaseWorker"):
        self._worker = worker
        self._held = False
        self._waiting = False
        self.owner = worker.config.worker_id       # in the endpoint slots it takes

    async def take(self) -> None:
        await self._worker._semaphore.acquire()
        self._held = True
        if self._waiting:
            self._waiting = False
            self._worker._waiting -= 1

    def wait_outside(self) -> None:
        """The task waits for something else (an endpoint slot): the worker slot is free."""
        if self._held:
            self._worker._semaphore.release()
            self._held = False
        if not self._waiting:
            self._waiting = True
            self._worker._waiting += 1

    def done(self) -> None:
        if self._held:
            self._worker._semaphore.release()
            self._held = False
        if self._waiting:
            self._waiting = False
            self._worker._waiting -= 1


@dataclass
class WorkerConfig:
    """Configuration for a worker instance"""
    worker_type: str
    worker_id: str
    consumer_group: str
    redis_url: str = None  # Not used with cluster
    assigned_shards: List[int] = None
    max_concurrent: int = 10
    # Tasks waiting for an endpoint's slot (status queued, core/concurrency.py) hold no
    # worker slot; at most this many wait in one worker (None: 50 x max_concurrent - a
    # waiting task costs a Redis check a second; too few and a long queue for one model
    # fills them, and the worker stops reading other runs' tasks)
    max_waiting: Optional[int] = None
    batch_size: int = 10
    block_timeout: int = 5000  # milliseconds
    heartbeat_interval: int = 30  # seconds

    # Handler configuration support (NEW)
    handler_configs: Dict[str, Dict[str, Any]] = None
    enabled_task_types: List[str] = None

    # Extensibility for additional configs
    extra: Dict[str, Any] = None

    def __post_init__(self):
        """Initialize optional fields"""
        if self.handler_configs is None:
            self.handler_configs = {}
        if self.enabled_task_types is None:
            self.enabled_task_types = ['all']
        if self.extra is None:
            self.extra = {}
        if self.assigned_shards is None:
            self.assigned_shards = []

    def get_handler_config(self, protocol: str) -> Dict[str, Any]:
        """Get configuration for a specific handler protocol"""
        return self.handler_configs.get(protocol, {})

    def __getattr__(self, name):
        """Allow access to extra config as attributes for backward compatibility"""
        if name == '__dict__':
            # Prevent infinite recursion
            raise AttributeError(name)
        if hasattr(self, 'extra') and self.extra and name in self.extra:
            return self.extra[name]
        # For backward compatibility with existing code that accesses __dict__
        if hasattr(self, '__dict__') and name in self.__dict__:
            return self.__dict__[name]
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")


class BaseWorker(ABC, LoggingMixin, PendingRecoveryMixin):
    """
    Base class for all Gleitzeit workers - Redis Cluster optimized.

    Features:
    - Redis Cluster with connection pooling per node
    - Hash-tag based sharding for workflow locality
    - Concurrent processing with semaphore
    - Health monitoring and heartbeat
    - Graceful shutdown
    - Structured error logging to Redis via LoggingMixin
    """

    # optional features this worker holds to, written to its registry entry (a request that needs
    # one checks every live worker of the type that decides it - api/routes/workflows.py)
    FEATURES: tuple = ()

    def __init__(self, config: WorkerConfig):
        # Process exit code after run() returns (EXIT_STOPPED: stopped on request)
        self.exit_code = 0
        super().__init__()  # Initialize LoggingMixin
        self.config = config
        self.logger = logging.getLogger(f"{config.worker_type}.{config.worker_id}")
        self.redis: Optional[GleitzeitRedisCluster] = None

        # Worker state
        self._running = False
        self._semaphore = asyncio.Semaphore(config.max_concurrent)
        self._waiting = 0                    # in flight, but waiting for an endpoint slot
        # (stream, message id) -> its processing; by stream too: one worker reads
        # several shard streams, and the same id can occur on two of them
        self._in_flight: Dict[Tuple[str, str], asyncio.Task] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self.messages_processed = 0
        self.messages_failed = 0
        self.started_at = datetime.utcnow()

        # Consumer groups tracking
        self._consumer_groups_created = set()

        # Sharding - default to all 16 shards
        self.assigned_shards = config.assigned_shards or list(range(16))

    async def initialize(self):
        """Initialize worker with Redis Cluster"""
        # Initialize Redis Cluster connection with pooling
        # Pass redis_url from config if available
        self.redis = GleitzeitRedisCluster(redis_url=self.config.redis_url)
        await self.redis.initialize()

        # Custom initialization for specific worker types
        await self.on_initialize()

        # Register worker in service discovery
        await self._register_worker()

        self.logger.info(f"Worker {self.config.worker_id} initialized with Redis Cluster, shards {self.assigned_shards}")

    @abstractmethod
    async def on_initialize(self):
        """Override for custom initialization"""
        pass

    @abstractmethod
    def get_base_streams(self) -> List[str]:
        """
        Return base stream names (without shard suffix).
        Example: ["task:ready", "task:retry"]
        """
        pass

    async def log_worker_error(
        self,
        operation: str,
        error: Exception,
        workflow_id: Optional[str] = None,
        task_id: Optional[str] = None,
        **extra_metadata
    ):
        """
        Log worker error to Redis with full context.

        This is a convenience method that wraps StatelessLogService.log_error()
        with automatic worker context extraction.

        Args:
            operation: Name of the operation that failed (e.g., "process_dependency")
            error: The exception that occurred
            workflow_id: Optional workflow ID
            task_id: Optional task ID
            **extra_metadata: Additional metadata to include in the log

        Example:
            try:
                await self.resolve_dependency(task_id, workflow_id)
            except Exception as e:
                await self.log_worker_error(
                    "resolve_dependency",
                    e,
                    workflow_id=workflow_id,
                    task_id=task_id,
                    dependency_name=dep_name
                )
        """
        from ..core.stateless_log_service import StatelessLogService
        import traceback

        error_type = type(error).__name__
        stack_trace = ''.join(traceback.format_exception(
            type(error), error, error.__traceback__
        ))

        # Build metadata with worker context
        metadata = {
            'worker_id': self.config.worker_id,
            'worker_type': self.config.worker_type,
            'operation': operation,
            'error_message': str(error),
            **extra_metadata
        }

        try:
            await StatelessLogService.log_error(
                redis=self.redis,
                message=f"{self.__class__.__name__}.{operation} failed: {str(error)}",
                workflow_id=workflow_id,
                task_id=task_id,
                component=self.__class__.__name__,
                error_type=error_type,
                stack_trace=stack_trace,
                metadata=metadata
            )
        except Exception as log_err:
            # Fallback to standard logging if Redis logging fails
            logger.error(f"Failed to log error to Redis: {log_err}")
            logger.error(f"{operation} failed: {error}", exc_info=True)

    async def log_worker_info(
        self,
        operation: str,
        message: str,
        workflow_id: Optional[str] = None,
        task_id: Optional[str] = None,
        **metadata
    ) -> None:
        """
        Log worker info event to Redis.

        Args:
            operation: Name of the operation (e.g., "task_execution_started")
            message: Info message
            workflow_id: Optional workflow ID
            task_id: Optional task ID
            **metadata: Additional metadata to include
        """
        from ..core.stateless_log_service import StatelessLogService

        try:
            await StatelessLogService.log_info(
                redis=self.redis,
                message=f"{self.config.worker_type}.{operation}: {message}",
                workflow_id=workflow_id,
                task_id=task_id,
                component=self.config.worker_type,
                operation=operation,
                metadata={
                    'worker_id': self.config.worker_id,
                    'shard': self.config.assigned_shards[0] if self.config.assigned_shards else None,
                    **metadata
                }
            )
        except Exception as e:
            logger.warning(f"Failed to log worker info: {e}")

    async def log_worker_debug(
        self,
        operation: str,
        message: str,
        workflow_id: Optional[str] = None,
        task_id: Optional[str] = None,
        sample_rate: float = 0.1,
        **metadata
    ) -> None:
        """
        Log worker debug event to Redis (with sampling).

        Args:
            operation: Name of the operation
            message: Debug message
            workflow_id: Optional workflow ID
            task_id: Optional task ID
            **metadata: Additional metadata to include
        """
        from ..core.stateless_log_service import StatelessLogService

        try:
            await StatelessLogService.log_debug(
                redis=self.redis,
                message=f"{self.config.worker_type}.{operation}: {message}",
                workflow_id=workflow_id,
                task_id=task_id,
                component=self.config.worker_type,
                operation=operation,
                metadata={
                    'worker_id': self.config.worker_id,
                    'shard': self.config.assigned_shards[0] if self.config.assigned_shards else None,
                    **metadata
                },
                sample_rate=sample_rate  # 10% of debug lines by default
            )
        except Exception as e:
            logger.warning(f"Failed to log worker debug: {e}")

    async def log_worker_warning(
        self,
        operation: str,
        message: str,
        workflow_id: Optional[str] = None,
        task_id: Optional[str] = None,
        **metadata
    ) -> None:
        """
        Log worker warning to Redis.

        Args:
            operation: Name of the operation
            message: Warning message
            workflow_id: Optional workflow ID
            task_id: Optional task ID
            **metadata: Additional metadata to include
        """
        from ..core.stateless_log_service import StatelessLogService

        try:
            await StatelessLogService.log_warning(
                redis=self.redis,
                message=f"{self.config.worker_type}.{operation}: {message}",
                workflow_id=workflow_id,
                task_id=task_id,
                component=self.config.worker_type,
                warning_type=operation,
                metadata={
                    'worker_id': self.config.worker_id,
                    'shard': self.config.assigned_shards[0] if self.config.assigned_shards else None,
                    **metadata
                }
            )
        except Exception as e:
            logger.warning(f"Failed to log worker warning: {e}")

    @abstractmethod
    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        """
        Process a single message from the stream.

        Args:
            stream: Stream key the message came from
            message_id: Redis stream message ID
            data: Message data

        Returns:
            True if message was processed successfully and should be ACK'd
            False if message failed and should not be ACK'd
        """
        pass

    def get_stream_patterns(self) -> Dict[bytes, bytes]:
        """Get cluster-compatible stream patterns with hash tags"""
        patterns = {}
        for base_stream in self.get_base_streams():
            for shard in self.assigned_shards:
                # Use hash tag format for cluster routing
                # Use ">" to read new messages (including those from before group creation)
                # The pending recovery mixin handles stuck messages separately
                stream_key = f"{{shard:{shard}}}:{base_stream}".encode()
                patterns[stream_key] = b">"
        return patterns

    async def run(self):
        """Main worker loop"""
        self._running = True

        # Setup graceful shutdown
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._handle_shutdown)

        # Start heartbeat task
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        # Start pending recovery (adopts messages of dead consumers) and schedule
        # a drain of our own pending messages before reading anything new
        await self.start_recovery_task()
        try:                                 # endpoint slots it held before a restart
            freed = await release_stale(self.redis, self.config.worker_id)
            if freed:
                self.logger.info(f"Freed {freed} endpoint slot(s) held before the restart")
        except Exception as e:
            self.logger.warning(f"Could not free endpoint slots held before the restart: {e}")

        try:
            while self._running:
                try:
                    # Read from sharded streams
                    streams = self.get_stream_patterns()

                    # Ensure consumer groups exist
                    await self._ensure_consumer_groups(streams)

                    # Re-process our own pending messages (startup, failed
                    # messages, claimed ones) - except those running right now
                    # (they are pending until acknowledged)
                    now = loop.time()
                    if self.own_pending_due(now):
                        await self.drain_own_pending(now, skip=set(self._in_flight))
                        continue

                    # Up to max_concurrent messages run at a time; a new one is
                    # read as soon as a slot is free. (A batch used to be read and
                    # waited for as a whole - one slow task, an LLM call, held up
                    # every task behind it while the other slots were idle.)
                    # (a task waiting for an endpoint slot holds none - up to max_waiting of them)
                    max_waiting = self.config.max_waiting
                    if max_waiting is None:
                        max_waiting = 50 * self.config.max_concurrent
                    free = min(self.config.max_concurrent - (len(self._in_flight) - self._waiting),
                               self.config.max_concurrent + max_waiting - len(self._in_flight))
                    if free <= 0:
                        await asyncio.wait(set(self._in_flight.values()), timeout=1.0,
                                           return_when=asyncio.FIRST_COMPLETED)
                        continue

                    # At most `free` messages in all: Redis applies COUNT per stream, so
                    # one read over the 16 shard streams could take up to 16 x free -
                    # tasks then queued in this worker while the others had nothing to
                    # do (the suite took 3.5 min instead of 80 s once many tasks could
                    # wait for an endpoint). First shard by shard without blocking,
                    # from a different shard each time (every run gets its turn);
                    # only if there is nothing, a blocking read for one message.
                    budget = min(self.config.batch_size, free)
                    taken = 0
                    keys = list(streams)
                    self._read_from = (getattr(self, "_read_from", -1) + 1) % max(len(keys), 1)
                    for key in keys[self._read_from:] + keys[:self._read_from]:
                        if taken >= budget:
                            break
                        messages = await self.redis.xreadgroup(
                            self.config.consumer_group.encode(), self.config.worker_id.encode(),
                            {key: streams[key]}, count=budget - taken)
                        for stream_key, stream_messages in messages or []:
                            for msg_id, data in stream_messages:
                                self._start(stream_key.decode(), msg_id.decode(), data)
                                taken += 1
                    if taken:
                        continue

                    # Blocking read of new messages (short while tasks run, so
                    # the loop keeps up with own pending messages and shutdown)
                    messages = await self.redis.xreadgroup(
                        self.config.consumer_group.encode(),
                        self.config.worker_id.encode(),
                        streams,
                        count=1,
                        block=self.config.block_timeout if not self._in_flight else 1000
                    )

                    for stream_key, stream_messages in messages or []:
                        for msg_id, data in stream_messages:
                            self._start(stream_key.decode(), msg_id.decode(), data)

                except Exception as e:
                    self.logger.error(f"Error in worker loop: {e}", exc_info=True)
                    await asyncio.sleep(1)

        finally:
            self._running = False
            if self._in_flight:              # let running messages finish (they ACK themselves)
                await asyncio.gather(*self._in_flight.values(), return_exceptions=True)
            heartbeat_task.cancel()
            await self.stop_recovery_task()  # Stop recovery task
            await self._cleanup()

    def _start(self, stream: str, msg_id: str, data) -> None:
        """Process a message in the background; it is "in flight" until done."""
        task = asyncio.create_task(self._process_with_semaphore(stream, msg_id, data))
        key = (stream, msg_id)
        self._in_flight[key] = task
        task.add_done_callback(lambda _t, k=key: self._in_flight.pop(k, None))

    async def _ensure_consumer_groups(self, streams: Dict[bytes, bytes]):
        """Create consumer groups if they don't exist"""
        for stream_key in streams.keys():
            if stream_key not in self._consumer_groups_created:
                try:
                    await self.redis.xgroup_create(
                        stream_key,
                        self.config.consumer_group.encode(),
                        id=b"0",
                        mkstream=True
                    )
                    self._consumer_groups_created.add(stream_key)
                    self.logger.debug(f"Created consumer group for {stream_key.decode()}")
                except Exception as e:
                    if "BUSYGROUP" in str(e):
                        # Already exists (every restart): done too - it used to be
                        # re-created on every loop iteration
                        self._consumer_groups_created.add(stream_key)
                    else:
                        self.logger.warning(f"Could not create consumer group: {e}")

    async def _process_with_semaphore(self, stream: str, msg_id: str, raw_data: Dict):
        """Process message with concurrency control and proper ACK/NACK handling"""
        slot = _WorkerSlot(self)
        await slot.take()
        token = WORKER_SLOT.set(slot)
        try:
            try:
                # Decode data
                data = {}
                for k, v in raw_data.items():
                    key = k.decode() if isinstance(k, bytes) else k
                    value = v.decode() if isinstance(v, bytes) else v
                    data[key] = value

                # Process message and get success status
                success = await self.process_message(stream, msg_id, data)

                if success:
                    # Only ACK if processing was successful
                    await self.redis.xack(
                        stream.encode(),
                        self.config.consumer_group.encode(),
                        msg_id.encode()
                    )
                    self.messages_processed += 1
                    self.logger.debug(f"Successfully processed and ACK'd message {msg_id}")
                else:
                    # Don't ACK - the message stays pending and is re-processed by
                    # drain_own_pending(); after MAX_DELIVERIES it goes to the DLQ.
                    self.messages_failed += 1
                    self.logger.warning(f"Message {msg_id} processing failed, not ACK'd (will retry)")

            except Exception as e:
                # Don't ACK on exception either - same retry path as above
                self.logger.error(f"Exception processing message {msg_id}: {e}", exc_info=True)
                self.messages_failed += 1
        finally:
            WORKER_SLOT.reset(token)
            slot.done()

    async def _register_worker(self):
        """Register worker in Redis Cluster for service discovery"""
        worker_info = {
            "worker_type": self.config.worker_type,
            "worker_id": self.config.worker_id,
            "shards": json.dumps(self.assigned_shards),
            "started_at": self.started_at.isoformat(),
            # stopping: told to stop, finishing what it runs (see _heartbeat_loop)
            "status": "running" if self._running else "stopping",
            # Real hostname + OS pid so `serve` can tell whether a registered worker
            # is a live process on this machine (previously host was always "localhost"
            # and pid was the event loop's thread id).
            "host": socket.gethostname(),
            "pid": os.getpid(),
            # what it holds to beyond its version label (always written: the entry is refreshed in place)
            "features": ",".join(self.FEATURES),
        }
        # task processes stopped by a signal: they make no progress until their
        # timeout - reported, not resumed (whoever stopped them meant it)
        # (always written: the entry is a hash refreshed in place, a field left
        # out would keep its old value)
        frozen = stopped_children()
        worker_info["frozen_task_processes"] = ",".join(map(str, frozen))
        if frozen != getattr(self, "_frozen_children", []):
            if frozen:
                self.logger.warning(f"Task process(es) stopped by a signal (frozen): PID {', '.join(map(str, frozen))} "
                                    f"- they run nothing until resumed (kill -CONT) or their timeout")
            self._frozen_children = frozen

        # Registry entry (60s TTL) + alive index, see core/worker_registry.py
        await register_worker(self.redis, self.config.worker_type, self.config.worker_id, worker_info)

    async def _heartbeat_loop(self):
        """Send periodic heartbeats with enhanced metrics - until the worker's
        run loop cancels it, after its running messages finished: a worker told
        to stop (`worker stop`, `--restart`) is alive while it drains them. A
        heartbeat stopped at once let its registry entry expire with a task
        still running, and another worker claimed that task and ran it a second
        time (audit 0.5.6, E1)."""
        while True:
            try:
                await self._register_worker()  # Refresh registration

                # Check for worker commands
                await self._check_worker_commands()

                # Calculate metrics
                uptime = (datetime.utcnow() - self.started_at).total_seconds()
                processing_rate = self.messages_processed / uptime if uptime > 0 else 0
                error_rate = self.messages_failed / self.messages_processed if self.messages_processed > 0 else 0

                # Collect system stats if enabled
                system_stats = {}
                try:
                    import psutil
                    process = psutil.Process()
                    system_stats = {
                        b"memory_mb": str(round(process.memory_info().rss / 1024 / 1024, 2)).encode(),
                        b"cpu_percent": str(round(process.cpu_percent(interval=0.1), 2)).encode(),
                        b"num_threads": str(process.num_threads()).encode()
                    }
                except ImportError:
                    self.logger.debug("psutil not available, skipping system stats")
                except Exception as e:
                    self.logger.debug(f"Failed to collect system stats: {e}")

                # Update metrics (also on shard 0)
                metrics_key = f"{{shard:0}}:worker:metrics:{self.config.worker_id}"
                metrics_data = {
                    b"processed": str(self.messages_processed).encode(),
                    b"failed": str(self.messages_failed).encode(),
                    b"uptime": str(round(uptime, 2)).encode(),
                    b"last_heartbeat": datetime.utcnow().isoformat().encode(),
                    b"processing_rate": str(round(processing_rate, 4)).encode(),
                    b"error_rate": str(round(error_rate, 4)).encode()
                }

                # Add system stats if available
                metrics_data.update(system_stats)

                await self.redis.hset(metrics_key.encode(), mapping=metrics_data)

                await asyncio.sleep(self.config.heartbeat_interval)

            except Exception as e:
                self.logger.error(f"Heartbeat error: {e}")
                await asyncio.sleep(5)

    def _handle_shutdown(self):
        """Handle graceful shutdown"""
        self.logger.info(f"Shutdown signal received for {self.config.worker_id}")
        self._running = False
        self._stop_event().set()

    def _stop_event(self) -> asyncio.Event:
        """Event set on shutdown (created lazily inside the running loop)."""
        if not hasattr(self, '_stop_evt'):
            self._stop_evt = asyncio.Event()
            if not self._running:
                self._stop_evt.set()
        return self._stop_evt

    async def sleep_unless_stopped(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning early (True) as soon as shutdown starts.

        Use this instead of asyncio.sleep() in worker loops with long intervals,
        so a SIGTERM is honoured immediately instead of after the interval.
        """
        try:
            await asyncio.wait_for(self._stop_event().wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _check_worker_commands(self):
        """
        Check for worker management commands from API.

        This method is called during each heartbeat to check if the API
        has sent any commands to this worker (restart, stop, reload).

        Commands are stored in Redis with a 60-second TTL and are deleted
        immediately after processing to prevent duplicate execution.

        Supported commands:
        - restart: Graceful shutdown (orchestrator will restart)
        - stop: Graceful shutdown without restart
        - reload: Reload configuration from Redis
        """
        try:
            command_key = f"{{shard:0}}:worker:command:{self.config.worker_id}"
            command_data = await self.redis.get(command_key.encode())

            if command_data:
                command = json.loads(command_data.decode())
                command_type = command.get('command')
                timestamp = command.get('timestamp', 0)

                # Only process commands that are less than 60 seconds old
                import time
                if time.time() - timestamp < 60:
                    self.logger.info(f"Received command: {command_type}")

                    # Delete command to prevent reprocessing
                    await self.redis.delete(command_key.encode())

                    # Handle command
                    if command_type == 'stop':
                        await self._handle_stop_command(command)
                    elif command_type == 'restart':
                        await self._handle_restart_command(command)
                    elif command_type == 'reload':
                        await self._handle_reload_command(command)
                    else:
                        self.logger.warning(f"Unknown command type: {command_type}")
                else:
                    # Command too old, delete it
                    await self.redis.delete(command_key.encode())

        except Exception as e:
            self.logger.error(f"Error checking worker commands: {e}")

    async def _handle_stop_command(self, command: Dict[str, Any]):
        """
        Handle stop command - graceful shutdown without restart.

        Updates worker status to 'stopping' and triggers graceful shutdown
        by setting self._running = False.

        Args:
            command: Command dict with 'reason' field
        """
        reason = command.get('reason', 'API stop command')
        self.logger.info(f"Stopping worker: {reason}")

        # Update status
        worker_key = f"{{shard:0}}:worker:registry:{self.config.worker_type}:{self.config.worker_id}"
        await self.redis.hset(
            worker_key.encode(),
            b"status", b"stopping"
        )

        # Trigger shutdown; the exit code tells `gleitzeit serve` not to restart it
        self.exit_code = EXIT_STOPPED
        self._running = False

    async def _handle_restart_command(self, command: Dict[str, Any]):
        """
        Handle restart command - graceful shutdown with restart by orchestrator.

        Updates worker status to 'restarting', records restart reason and timestamp,
        then triggers graceful shutdown. The process orchestrator will automatically
        restart the worker process.

        Args:
            command: Command dict with 'reason' field

        Example:
            Via API: POST /system/workers/timer-async/restart?reason=Apply+fixes
        """
        reason = command.get('reason', 'API restart command')
        self.logger.info(f"Restarting worker: {reason}")

        # Mark for restart
        worker_key = f"{{shard:0}}:worker:registry:{self.config.worker_type}:{self.config.worker_id}"
        await self.redis.hset(
            worker_key.encode(),
            mapping={
                b"status": b"restarting",
                b"restart_reason": reason.encode(),
                b"restart_requested_at": datetime.utcnow().isoformat().encode()
            }
        )

        # Trigger shutdown (process manager will restart if configured)
        self._running = False

    async def _handle_reload_command(self, command: Dict[str, Any]):
        """
        Handle reload command - hot reload configuration without restart.

        Reloads worker configuration from Redis. Subclasses can override this
        method to implement specific reload logic (e.g., reload handler configs,
        update rate limits, etc.).

        Args:
            command: Command dict

        Note:
            Default implementation only logs. Subclasses should override for
            actual reload functionality.
        """
        self.logger.info("Reloading worker configuration")

        try:
            # Reload configuration from Redis if available
            config_key = f"{{shard:0}}:worker:config:{self.config.worker_id}"
            config_data = await self.redis.hgetall(config_key.encode())

            if config_data:
                self.logger.info("Configuration reloaded successfully")
                # Note: Actual config reload depends on worker implementation
                # Subclasses can override this method for specific reload logic
            else:
                self.logger.warning("No configuration found to reload")

        except Exception as e:
            self.logger.error(f"Error reloading configuration: {e}")

    async def _emit_to_dead_letter_queue(self, stream: str, msg_id: str, data: Any, error: str = None):
        """Emit failed messages to dead letter queue (stateless - no tracking)"""
        try:
            # Extract workflow_id and task_id if available
            if isinstance(data, dict):
                workflow_id = data.get('workflow_id', 'unknown')
                task_id = data.get('task_id', 'unknown')
                data_str = json.dumps(data)
            else:
                workflow_id = 'unknown'
                task_id = 'unknown'
                data_str = str(data)

            # Emit to dead letter queue stream (for monitoring/alerting)
            dlq_stream = "dead_letter:tasks"

            # Prepare the DLQ message
            dlq_data = {
                b"original_stream": stream.encode(),
                b"message_id": msg_id.encode(),
                b"workflow_id": workflow_id.encode() if isinstance(workflow_id, str) else workflow_id,
                b"task_id": task_id.encode() if isinstance(task_id, str) else task_id,
                b"error": (error or "Processing failed").encode(),
                b"failed_at": datetime.utcnow().isoformat().encode(),
                b"worker_id": self.config.worker_id.encode(),
                b"original_data": data_str.encode()
            }

            await self.redis.xadd(dlq_stream.encode(), dlq_data)

            self.logger.info(f"Message {msg_id} from {stream} logged to dead letter queue")

        except Exception as e:
            self.logger.error(f"Failed to emit to dead letter queue: {e}", exc_info=True)

    async def _cleanup(self):
        """Cleanup worker resources"""
        # Cancel any active tasks
        for task in self._tasks.values():
            task.cancel()

        # NOTE: the consumer is deliberately NOT removed from its groups here.
        # XGROUP DELCONSUMER would discard its pending messages - i.e. exactly the
        # messages that were in flight when we were stopped. They stay pending and
        # are re-processed when this worker (same worker_id) starts again, or
        # claimed by another worker once this one's registry entry has expired.

        # Unregister worker from cluster
        await unregister_worker(self.redis, self.config.worker_type, self.config.worker_id)

        # Close Redis Cluster connections
        if self.redis:
            await self.redis.close()

        self.logger.info(f"Worker {self.config.worker_id} cleaned up")

    # Helper methods for cluster operations

    def get_workflow_key(self, workflow_id: str, key_type: str) -> str:
        """
        Get cluster-compatible workflow key with hash tag.

        All keys for a workflow use the same hash tag to ensure they're
        on the same Redis node, enabling atomic operations.
        """
        import hashlib
        shard = int(hashlib.md5(workflow_id.encode()).hexdigest(), 16) % 16
        return f"{{shard:{shard}}}:workflow:{key_type}:{workflow_id}"

    def get_task_key(self, task_id: str, workflow_id: str) -> str:
        """Get cluster-compatible task key ensuring workflow locality"""
        import hashlib
        shard = int(hashlib.md5(workflow_id.encode()).hexdigest(), 16) % 16
        return f"{{shard:{shard}}}:task:status:{task_id}"

    def get_stream_key(self, base_stream: str, workflow_id: str) -> str:
        """Get cluster-compatible stream key for workflow"""
        import hashlib
        shard = int(hashlib.md5(workflow_id.encode()).hexdigest(), 16) % 16
        return f"{{shard:{shard}}}:{base_stream}"

    async def pipeline_for_workflow(self, workflow_id: str):
        """
        Create a pipeline for a workflow.

        All operations for a workflow go to the same Redis node
        due to hash tags, so pipelining works perfectly!
        """
        return self.redis.pipeline(transaction=False)