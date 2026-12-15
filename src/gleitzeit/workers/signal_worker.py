"""
Signal worker Gleitzeit

Handles signal-based task waking and workflow coordination using the worker architecture.
"""

import asyncio
import json
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime
import time

from .base import BaseWorker, WorkerConfig
from ..core.sharding import default_sharding
from ..core.leader_election import LeaderElection, LeaderStatus
from ..core.events import EventType
from ..core.event_store import EventStore, EventLevel

logger = logging.getLogger(__name__)

# Set of the `signal:registry:<workflow>:<name>` keys of signals sent but not yet
# delivered - the SignalWorker reads this instead of scanning the keyspace
from ..core.signals import SIGNALS_ANNOUNCED  # noqa: E402  (one name for the announce index)
from ..core import signals  # noqa: E402


class SignalWorker(BaseWorker):
    """
    Worker that processes signals and wakes waiting tasks.

    Features:
    - Signal delivery to waiting tasks
    - Signal timeout handling
    - Workflow-scoped signal isolation
    - Leader election for signal processing
    """

    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        self.leader_election: Optional[LeaderElection] = None
        self.leader_key = default_sharding.get_global_key("signal:leader")
        self.leader_ttl = 10  # seconds
        self.last_heartbeat = 0
        self.check_interval = 0.5  # Check more frequently than timers
        # Safety net: list announced signals missing from the index (the registry
        # keys are the source of truth) - a lost index entry delays, never loses
        self.reindex_interval = 300.0
        self._last_reindex = 0.0

    async def on_initialize(self):
        """Initialize signal worker resources"""
        # Initialize event store for publishing signal events
        self.event_store = EventStore(self.redis, config={
            'max_events_per_workflow': 10000,
            'event_ttl_seconds': 86400 * 30  # 30 days
        })

        # Signals announced before the index existed (or orphaned): list them
        await self._reindex()

        # Initialize atomic leader election
        self.leader_election = LeaderElection(
            self.redis,
            self.leader_key,
            self.config.worker_id,
            self.leader_ttl
        )
        logger.info(f"SignalWorker initialized with atomic leader election and event store")

    def get_base_streams(self) -> List[str]:
        """Return streams this worker consumes from"""
        # Signal worker doesn't consume streams - it processes Redis state
        return []

    async def run(self):
        """Enhanced run method with leader election and signal processing"""
        logger.info(f"Worker {self.config.worker_id} starting with consumer group {self.config.consumer_group}")

        self._running = True  # Important: Set running flag!

        # Start heartbeat task (includes worker registration and command checking)
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        # Start leader election task
        election_task = asyncio.create_task(self._leader_election_loop())

        # Start signal processing (only if leader)
        signal_task = asyncio.create_task(self._signal_processing_loop())

        try:
            # until the worker stops; the heartbeat runs until it is cancelled (base.py)
            await asyncio.gather(election_task, signal_task)
        except asyncio.CancelledError:
            logger.info("Worker cancelled")
        finally:
            # Cleanup
            heartbeat_task.cancel()
            if self.leader_election and self.leader_election.is_leader:
                await self.leader_election.release()

    async def _leader_election_loop(self):
        """Participate in atomic leader election for signal processing"""
        logger.info(f"Starting atomic leader election loop for {self.config.worker_id}")
        while self._running:
            try:
                # Atomic leader election
                status = await self.leader_election.try_elect()

                if status == LeaderStatus.BECAME_LEADER:
                    logger.info(f"Worker {self.config.worker_id} became signal leader")
                elif status == LeaderStatus.LOST_LEADERSHIP:
                    logger.info(f"Worker {self.config.worker_id} lost signal leadership")

                await asyncio.sleep(self.leader_ttl // 3)  # Heartbeat interval

            except Exception as e:
                logger.error(f"Leader election error: {e}")
                await asyncio.sleep(1)

    async def _signal_processing_loop(self):
        """Process signals (only when leader)"""
        logger.info(f"Signal processing loop started for {self.config.worker_id}")
        iteration = 0

        while self._running:
            try:
                iteration += 1
                # Log every 20th iteration to avoid spam, but always log first few
                if iteration <= 3 or iteration % 20 == 0:
                    logger.info(f"Signal processing loop iteration {iteration}")

                if self.leader_election and self.leader_election.is_leader:
                    if time.time() - self._last_reindex >= self.reindex_interval:
                        await self._reindex()

                    # Process workflow signal streams with timeout to prevent hanging
                    try:
                        await asyncio.wait_for(
                            self._process_workflow_signals(),
                            timeout=5.0
                        )
                    except asyncio.TimeoutError:
                        logger.warning("Signal processing timed out after 5s, continuing")

                    # Check for signal timeouts
                    await self._check_signal_timeouts()

                await asyncio.sleep(self.check_interval)

            except Exception as e:
                logger.error(f"Signal processing error: {e}", exc_info=True)
                await asyncio.sleep(1)

        logger.info(f"Signal processing loop ended for {self.config.worker_id}")

    async def _reindex(self):
        """Add announced signals missing from the index (startup + every 5 min)."""
        self._last_reindex = time.time()
        added = 0
        async for key in self.redis.scan_iter(match=b"signal:registry:*", count=1000):
            added += await self.redis.sadd(SIGNALS_ANNOUNCED, key)
        if added:
            logger.info(f"Indexed {added} announced signal(s) missing from the index")

    async def _process_workflow_signals(self):
        """Deliver pending signals to the tasks waiting for them.

        A sent signal is stored in the target workflow's signal stream (its
        mailbox) and announced in `signal:registry:<workflow>:<name>` (TTL). As
        long as nobody waits for it, it stays there, so a task that starts
        waiting later still receives it. Only the elected leader runs this.
        """
        try:
            # The index of announced signals (a keyspace SCAN here ran twice a
            # second and cost time proportional to every key in Redis)
            for registry_key in await self.redis.smembers(SIGNALS_ANNOUNCED):
                key_str = registry_key.decode() if isinstance(registry_key, bytes) else registry_key
                if not await self.redis.exists(registry_key):
                    await self.redis.srem(SIGNALS_ANNOUNCED, registry_key)  # delivered or expired
                    try:   # entries v0.5.9 wrote have no expiry: they expired with the entry (GPT-127)
                        _, _, wf_id, sig_name = key_str.split(":", 3)
                        await signals.drop_unexpiring(self.redis, wf_id, sig_name)
                    except ValueError:
                        pass
                    continue
                try:
                    # signal:registry:<workflow_id>:<signal_name>
                    _, _, workflow_id, signal_name = key_str.split(":", 3)
                except ValueError:
                    logger.warning(f"Invalid registry key format: {key_str}")
                    continue
                try:
                    await self._deliver(workflow_id, signal_name, registry_key)
                except Exception as e:
                    logger.error(f"Error delivering signal {signal_name} to {workflow_id}: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"Error processing signal registry: {e}", exc_info=True)

    async def _deliver(self, workflow_id: str, signal_name: str, registry_key) -> None:
        waiting_key = default_sharding.get_signal_key("waiters", workflow_id, signal_name)
        if not await self.redis.scard(waiting_key):
            return  # nobody waits yet - keep the signal for later

        # Read the mailbox and take the oldest message with this name. Other
        # messages stay untouched (they used to be swallowed by a consumer group).
        stream_key = default_sharding.get_workflow_key("signals", workflow_id).encode()
        messages = await self.redis.xrange(stream_key, count=1000)
        # An expired signal is never delivered to a later wait of the same name, even when a
        # newer signal re-announced the name (GPT-89): drop it from the mailbox
        now = time.time()
        stale = [mid for mid, data in messages
                 if data.get(b"signal", b"").decode() == signal_name and signals.expired(data, now)]
        if stale:
            await self.redis.xdel(stream_key, *stale)
            messages = [(mid, data) for mid, data in messages if mid not in stale]
        match = next(((mid, data) for mid, data in messages
                      if data.get(b"signal", b"").decode() == signal_name), None)
        if match is None:
            await self.redis.delete(registry_key)  # announced signal no longer exists
            await self.redis.srem(SIGNALS_ANNOUNCED, registry_key)
            return

        msg_id, data = match
        if not await self._in_time_for_any(workflow_id, signal_name, msg_id):
            return  # it came after every waiter's deadline: their timeouts stand, the signal stays
        await self._handle_signal(workflow_id, msg_id, data)
        await self.redis.xdel(stream_key, msg_id)
        # More signals with the same name may still be waiting in the mailbox
        if not any(d.get(b"signal", b"").decode() == signal_name
                   for mid, d in messages if mid != msg_id):
            await self.redis.delete(registry_key)
            await self.redis.srem(SIGNALS_ANNOUNCED, registry_key)

    async def _too_late(self, workflow_id: str, task_id: str, arrived: Optional[float]) -> bool:
        """The signal arrived after this waiter's recorded deadline (GPT-90) - from the timeout
        index, or, once the timeout check removed it there, from the wait's own record (GPT-128)."""
        if arrived is None:
            return False
        deadline = await self.redis.zscore(default_sharding.get_global_key("signal:timeouts").encode(),
                                           f"{workflow_id}:{task_id}".encode())
        if deadline is None:
            raw = await self.redis.hget(
                default_sharding.get_signal_key("metadata", workflow_id, task_id).encode(), b"deadline")
            try:
                deadline = float(raw) if raw else None
            except ValueError:
                deadline = None
        return deadline is not None and arrived > deadline

    async def _in_time_for_any(self, workflow_id: str, signal_name: str, msg_id) -> bool:
        waiting_key = default_sharding.get_signal_key("waiters", workflow_id, signal_name)
        arrived = _arrival(msg_id)
        for raw_task_id in await self.redis.smembers(waiting_key):
            task_id = raw_task_id.decode() if isinstance(raw_task_id, bytes) else raw_task_id
            if not await self._too_late(workflow_id, task_id, arrived):
                return True
        return False

    async def _handle_signal(self, workflow_id: str, msg_id, signal_data: Dict):
        """Resume the tasks of `workflow_id` waiting for this signal.

        A signal that arrived after a waiter's recorded deadline does not complete it - its
        timeout stands, also when the timeout check runs after this pass (GPT-90). Arrival is
        the mailbox entry's Redis time (its ID); a signal that arrived in time and is processed
        late still counts."""
        signal_name = signal_data.get(b"signal", b"").decode()
        payload = json.loads(signal_data.get(b"payload", b"{}").decode() or "{}")
        waiting_key = default_sharding.get_signal_key("waiters", workflow_id, signal_name)
        arrived = _arrival(msg_id)

        for raw_task_id in await self.redis.smembers(waiting_key):
            task_id = raw_task_id.decode() if isinstance(raw_task_id, bytes) else raw_task_id
            if await self._too_late(workflow_id, task_id, arrived):
                continue                    # too late for this waiter: its timeout decides
            meta_key = default_sharding.get_signal_key("metadata", workflow_id, task_id).encode()
            meta = {k.decode(): v.decode() for k, v in (await self.redis.hgetall(meta_key)).items()}
            names = json.loads(meta.get("signal_names") or "[]") or [signal_name]
            signal_type = meta.get("signal_type", "wait")

            await self.event_store.store_event(
                event_type=EventType.SIGNAL_RECEIVED,
                workflow_id=workflow_id,
                task_id=task_id,
                level=EventLevel.IMPORTANT,
                data={'signal_name': signal_name, 'payload': payload}
            )

            if signal_type == "wait_all":
                # Collect payloads until every awaited signal has arrived
                received = json.loads(meta.get("received") or "{}")
                received[signal_name] = payload
                await self.redis.srem(waiting_key, task_id)
                if set(received) < set(names):
                    await self.redis.hset(meta_key, b"received", json.dumps(received).encode())
                    continue
                result = {"signal_received": True, "signals": received}
            else:
                # wait / wait_any: the first matching signal completes the task
                result = {"signal_received": True, "signal_name": signal_name, "payload": payload}

            await self._complete_waiting_task(workflow_id, task_id, names, result)

    async def _complete_waiting_task(self, workflow_id: str, task_id: str,
                                     names: List[str], result: Dict) -> None:
        # Unregister everywhere first, so no other signal or timeout touches it again
        for name in names:
            await self.redis.srem(default_sharding.get_signal_key("waiters", workflow_id, name), task_id)
        await self.redis.delete(default_sharding.get_signal_key("metadata", workflow_id, task_id).encode())
        await self.redis.zrem(default_sharding.get_global_key("signal:timeouts").encode(),
                              f"{workflow_id}:{task_id}".encode())
        if await self._cancelled(workflow_id, task_id):
            return                      # cancelled meanwhile: registrations removed, nothing else

        encoded = json.dumps(result).encode()
        await self.redis.hset(
            default_sharding.get_task_key(task_id, workflow_id).encode(),
            mapping={
                b"status": b"completed",
                b"signal_received_at": datetime.utcnow().isoformat().encode(),
                b"result": encoded,
            }
        )
        await self.redis.xadd(
            default_sharding.get_stream_key("task:completed", workflow_id).encode(),
            {
                b"workflow_id": workflow_id.encode(),
                b"task_id": task_id.encode(),
                b"result": encoded,
                b"timestamp": datetime.utcnow().isoformat().encode(),
            }
        )
        logger.info(f"Signal task {task_id} in {workflow_id} completed")

    async def _cancelled(self, workflow_id: str, task_id: str) -> bool:
        """The waiting task or its run was cancelled meanwhile: a timeout or a
        late signal must not overwrite that (it used to set failed/completed)."""
        status = await self.redis.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
        if status is not None and status.decode() == "cancelled":
            return True
        run = await self.redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"status")
        return run is not None and run.decode() == "cancelled"

    async def _check_signal_timeouts(self):
        """Fail signal tasks whose timeout has passed.

        A due entry is put into the settling set before it leaves the timeout index, and leaves
        the settling set only once its timeout is settled: a pass interrupted in between is
        finished by the next one, from that set (GPT-128) - the timeout is never lost."""
        timeouts_key = default_sharding.get_global_key("signal:timeouts").encode()
        settling_key = default_sharding.get_global_key("signal:timeouts:settling").encode()
        try:
            unfinished = list(await self.redis.srandmember(settling_key, 50) or [])
            expired = unfinished + [raw for raw in await self.redis.zrangebyscore(
                timeouts_key, 0, time.time(), start=0, num=50) if raw not in unfinished]
            for raw in expired:
                entry = raw.decode() if isinstance(raw, bytes) else raw
                await self.redis.sadd(settling_key, raw)
                await self.redis.zrem(timeouts_key, raw)
                await self._settle_timeout(entry)
                await self.redis.srem(settling_key, raw)
        except Exception as e:
            logger.error(f"Error checking signal timeouts: {e}", exc_info=True)

    async def _settle_timeout(self, entry: str) -> None:
        """Fail one wait whose deadline passed - unless it already received its signal in time
        or was cancelled. Safe to repeat: the settling set retries it after an interruption."""
        # "<workflow_id>:<task_id>" (old format: "signal:task:<workflow_id>:<task_id>")
        parts = entry.split(":")
        if len(parts) < 2:
            return
        workflow_id, task_id = parts[-2], parts[-1]
        task_key = default_sharding.get_task_key(task_id, workflow_id).encode()

        meta_key = default_sharding.get_signal_key("metadata", workflow_id, task_id).encode()
        meta = {k.decode(): v.decode() for k, v in (await self.redis.hgetall(meta_key)).items()}
        if not meta:
            # received its signal (or cleaned up) - or an earlier pass was interrupted after
            # removing the registration: then the task still waits, and it times out now
            if await self.redis.hget(task_key, b"status") != b"waiting":
                return
        else:
            logger.warning(f"Signal timeout for task {task_id} in workflow {workflow_id}")
            for name in json.loads(meta.get("signal_names") or "[]"):
                await self.redis.srem(default_sharding.get_signal_key("waiters", workflow_id, name), task_id)
            await self.redis.delete(meta_key)
        if await self._cancelled(workflow_id, task_id):
            return            # registrations removed; it stays cancelled

        await self.event_store.store_event(
            event_type=EventType.SIGNAL_TIMEOUT,
            workflow_id=workflow_id,
            task_id=task_id,
            level=EventLevel.IMPORTANT,
            data={'error': 'Signal wait timed out'}
        )
        await self.redis.hset(
            task_key,
            mapping={
                b"status": b"failed",
                b"error": b"Signal wait timed out",
                b"failed_at": datetime.utcnow().isoformat().encode()
            }
        )
        await self.redis.xadd(
            default_sharding.get_stream_key("task:failed", workflow_id).encode(),
            {
                b"workflow_id": workflow_id.encode(),
                b"task_id": task_id.encode(),
                b"error": b"Signal wait timed out",
                b"error_type": b"SignalTimeoutError",  # final outcome, not retried
                b"timestamp": datetime.utcnow().isoformat().encode()
            }
        )

    async def _release_leadership(self):
        """Release leadership when shutting down"""
        if self.is_leader:
            await self.redis.delete(self.leader_key.encode())
            logger.info(f"Worker {self.config.worker_id} released signal leadership")

    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        """Process signal-related messages

        Returns:
            True if message was processed successfully and should be ACK'd
            False if message failed and should not be ACK'd
        """
        # SignalWorker doesn't process stream messages directly
        # It reads directly from signal streams in its leader loop
        return True  # Always ACK since we don't actually process here


def _arrival(msg_id) -> Optional[float]:
    """When a mailbox entry arrived: the milliseconds of its stream ID (Redis time), in seconds."""
    try:
        text = msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)
        return int(text.split("-", 1)[0]) / 1000.0
    except (ValueError, AttributeError):
        return None
