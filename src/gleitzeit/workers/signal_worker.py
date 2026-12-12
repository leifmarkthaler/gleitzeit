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
from ..core import run_guard
from ..core.run_guard import RUN_CLOSED
from ..core.leader_election import LeaderElection, LeaderStatus
from ..core.events import EventType
from ..core.event_store import EventStore, EventLevel

logger = logging.getLogger(__name__)

# Set of the `signal:registry:<workflow>:<name>` keys of signals sent but not yet
# delivered - the SignalWorker reads this instead of scanning the keyspace
from ..core.signals import SIGNALS_ANNOUNCED  # noqa: E402  (one name for the announce index)

# One signal, delivered in one write (adversarial audit E04). It used to be
# separate commands - unregister the waiter, set the status, announce, take the
# signal out of the mailbox: a worker dying between them left a task waiting
# that no signal reaches any more (unregistered, not completed), or completed
# without the run hearing of it.
# KEYS[1] mailbox, KEYS[2] the run's state, KEYS[3] task:completed, KEYS[4] the
# messages being delivered (a set); then per
# waiter: its task hash, its signal metadata, the waiters sets to leave.
# ARGV[1] the mailbox message, ARGV[2] now, ARGV[3] the run; then per waiter: task id, kind
# (complete | partial), result or received-so-far (JSON), number of waiters sets.
# A task already completed, failed or cancelled (or its run cancelled) leaves
# its registrations and keeps its outcome.
_DELIVER = RUN_CLOSED + """
if run_closed(KEYS[2]) then return 0 end          -- the run is gone or archived: nothing written
local run = redis.call('HGET', KEYS[2], 'status')
-- first: this message is being delivered (KEYS[4]) - a pass after a failure
-- part way finishes it instead of keeping it as a signal for later waiters
redis.call('SADD', KEYS[4], ARGV[1])
local k, a = 5, 4
while a <= #ARGV do
  local task, kind, value, n = ARGV[a], ARGV[a + 1], ARGV[a + 2], tonumber(ARGV[a + 3])
  local task_key, meta_key = KEYS[k], KEYS[k + 1]
  -- the outcome first, then its announcement, the registrations last: a script
  -- failing part way (Lua does not roll back) is completed by the next pass,
  -- which still finds the waiter (C4)
  if kind == 'partial' then
    redis.call('HSET', meta_key, 'received', value)
  else
    local status = redis.call('HGET', task_key, 'status')
    if status ~= 'completed' and status ~= 'failed' and status ~= 'cancelled' and run ~= 'cancelled' then
      redis.call('HSET', task_key, 'status', 'completed', 'signal_received_at', ARGV[2], 'result', value,
                 'signal_announced', '0')
    end
    if redis.call('HGET', task_key, 'signal_announced') == '0' then
      redis.call('XADD', KEYS[3], '*', 'workflow_id', ARGV[3], 'task_id', task,
                 'result', redis.call('HGET', task_key, 'result'), 'timestamp', ARGV[2])
      redis.call('HSET', task_key, 'signal_announced', '1')
    end
    redis.call('DEL', meta_key)
  end
  for i = 1, n do redis.call('SREM', KEYS[k + 1 + i], task) end
  k, a = k + 2 + n, a + 4
end
redis.call('XDEL', KEYS[1], ARGV[1])
redis.call('SREM', KEYS[4], ARGV[1])
return 1
"""

# A timeout, in one write (E04): KEYS[1] task hash, KEYS[2] its signal metadata,
# KEYS[3] the run's state, KEYS[4] task:failed, KEYS[5..] its waiters sets.
# ARGV[1] task id, ARGV[2] workflow id, ARGV[3] now. 0: no longer waiting
# (signalled or cleaned up), -1: cancelled meanwhile (registrations removed),
# 1: failed and announced.
_TIME_OUT = RUN_CLOSED + """
if run_closed(KEYS[3]) then return -2 end         -- the run is gone or archived: nothing written
if redis.call('EXISTS', KEYS[2]) == 0 then return 0 end
-- the outcome first, then its announcement, the registrations last (C4: a
-- failure part way is completed by the next pass, which still finds the metadata)
local result = 1
if redis.call('HGET', KEYS[1], 'timeout_announced') ~= '0' then
  local status = redis.call('HGET', KEYS[1], 'status')
  if status == 'completed' or status == 'failed' or status == 'cancelled'
     or redis.call('HGET', KEYS[3], 'status') == 'cancelled' then
    result = -1
  else
    redis.call('HSET', KEYS[1], 'status', 'failed', 'error', 'Signal wait timed out', 'failed_at', ARGV[3],
               'timeout_announced', '0')
  end
end
if result == 1 then
  redis.call('XADD', KEYS[4], '*', 'workflow_id', ARGV[2], 'task_id', ARGV[1],
             'error', 'Signal wait timed out', 'error_type', 'SignalTimeoutError', 'timestamp', ARGV[3])
  redis.call('HSET', KEYS[1], 'timeout_announced', '1')
end
for i = 5, #KEYS do redis.call('SREM', KEYS[i], ARGV[1]) end
redis.call('DEL', KEYS[2])
return result
"""


def delivered_key(workflow_id: str) -> str:
    """Signals whose delivery started and has not finished (_DELIVER)."""
    return default_sharding.get_workflow_key("signals:delivering", workflow_id)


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
        stream_key = default_sharding.get_workflow_key("signals", workflow_id).encode()
        # a delivery that failed part way (its message marked delivered, not yet
        # out of the mailbox) is finished, whoever waits now (C4)
        unfinished = await self.redis.smembers(delivered_key(workflow_id))
        if not unfinished and not await self.redis.scard(waiting_key):
            # nobody waits yet - keep the signal for later; unless it is no longer
            # in the mailbox (delivered, and the pass that did it stopped before
            # removing its announcement)
            if not any(d.get(b"signal", b"").decode() == signal_name
                       for _, d in await self.redis.xrange(stream_key, count=1000)):
                await self.redis.delete(registry_key)
                await self.redis.srem(SIGNALS_ANNOUNCED, registry_key)
            return

        # Read the mailbox and take the oldest message with this name. Other
        # messages stay untouched (they used to be swallowed by a consumer group).
        messages = await self.redis.xrange(stream_key, count=1000)
        gone = unfinished - {mid for mid, _ in messages}
        if gone:                                   # delivered and out of the mailbox: finished
            await self.redis.srem(delivered_key(workflow_id), *gone)
            unfinished -= gone
        match = next(((mid, data) for mid, data in messages
                      if data.get(b"signal", b"").decode() == signal_name
                      and (not unfinished or mid in unfinished)), None)
        if match is None and unfinished:
            match = next(((mid, data) for mid, data in messages
                          if data.get(b"signal", b"").decode() == signal_name), None)
            if match is not None and not await self.redis.scard(waiting_key):
                return
        if match is None:
            await self.redis.delete(registry_key)  # announced signal no longer exists
            await self.redis.srem(SIGNALS_ANNOUNCED, registry_key)
            return

        msg_id, data = match
        await self._handle_signal(workflow_id, msg_id, data)
        # More signals with the same name may still be waiting in the mailbox
        if not any(d.get(b"signal", b"").decode() == signal_name
                   for mid, d in messages if mid != msg_id):
            await self.redis.delete(registry_key)
            await self.redis.srem(SIGNALS_ANNOUNCED, registry_key)

    async def _handle_signal(self, workflow_id: str, msg_id, signal_data: Dict):
        """Resume the tasks of `workflow_id` waiting for this signal - all of
        them, and the signal out of the mailbox, in one write (E04)."""
        signal_name = signal_data.get(b"signal", b"").decode()
        payload = json.loads(signal_data.get(b"payload", b"{}").decode() or "{}")
        waiting_key = default_sharding.get_signal_key("waiters", workflow_id, signal_name)
        now = datetime.utcnow().isoformat()

        keys = [default_sharding.get_workflow_key("signals", workflow_id),
                default_sharding.get_workflow_key("state", workflow_id),
                default_sharding.get_stream_key("task:completed", workflow_id),
                delivered_key(workflow_id)]
        args = [msg_id, now, workflow_id]
        settled = []                              # (task id, completed) - for events and timeouts
        for raw_task_id in sorted(await self.redis.smembers(waiting_key)):
            task_id = raw_task_id.decode() if isinstance(raw_task_id, bytes) else raw_task_id
            meta_key = default_sharding.get_signal_key("metadata", workflow_id, task_id)
            meta = {k.decode(): v.decode() for k, v in (await self.redis.hgetall(meta_key.encode())).items()}
            names = json.loads(meta.get("signal_names") or "[]") or [signal_name]
            signal_type = meta.get("signal_type", "wait")

            if signal_type == "wait_all":
                # Collect payloads until every awaited signal has arrived
                received = json.loads(meta.get("received") or "{}")
                received[signal_name] = payload
                if set(received) < set(names):
                    leave, kind, value = [signal_name], "partial", received
                else:
                    leave, kind, value = names, "complete", {"signal_received": True, "signals": received}
            else:
                # wait / wait_any: the first matching signal completes the task
                leave, kind = names, "complete"
                value = {"signal_received": True, "signal_name": signal_name, "payload": payload}
            keys += [default_sharding.get_task_key(task_id, workflow_id), meta_key]
            keys += [default_sharding.get_signal_key("waiters", workflow_id, n) for n in leave]
            args += [task_id, kind, json.dumps(value), str(len(leave))]
            settled.append((task_id, kind == "complete"))

        if not await self.redis.eval(_DELIVER, len(keys), *keys, *args):
            await run_guard.refused(self.redis, "signal_delivery", workflow_id, "gone or archived")
            return

        timeouts = default_sharding.get_global_key("signal:timeouts").encode()
        for task_id, completed in settled:
            await self.event_store.store_event(
                event_type=EventType.SIGNAL_RECEIVED,
                workflow_id=workflow_id,
                task_id=task_id,
                level=EventLevel.IMPORTANT,
                data={'signal_name': signal_name, 'payload': payload}
            )
            if completed:   # its timeout entry: harmless if left (no metadata, skipped)
                await self.redis.zrem(timeouts, f"{workflow_id}:{task_id}".encode())
                logger.info(f"Signal task {task_id} in {workflow_id} completed")

    async def _check_signal_timeouts(self):
        """Fail signal tasks whose timeout has passed."""
        timeouts_key = default_sharding.get_global_key("signal:timeouts").encode()
        try:
            expired = await self.redis.zrangebyscore(timeouts_key, 0, time.time(), start=0, num=50)
            for raw in expired:
                entry = raw.decode() if isinstance(raw, bytes) else raw
                # "<workflow_id>:<task_id>" (old format: "signal:task:<workflow_id>:<task_id>")
                parts = entry.split(":")
                if len(parts) < 2:
                    await self.redis.zrem(timeouts_key, raw)
                    continue
                workflow_id, task_id = parts[-2], parts[-1]

                meta_key = default_sharding.get_signal_key("metadata", workflow_id, task_id)
                names = json.loads((await self.redis.hget(meta_key.encode(), b"signal_names") or b"[]").decode())
                # one write (E04): it used to unregister first and fail the task
                # after - dying between left a task waiting nothing ends
                outcome = await self.redis.eval(
                    _TIME_OUT, 4 + len(names),
                    default_sharding.get_task_key(task_id, workflow_id), meta_key,
                    default_sharding.get_workflow_key("state", workflow_id),
                    default_sharding.get_stream_key("task:failed", workflow_id),
                    *[default_sharding.get_signal_key("waiters", workflow_id, n) for n in names],
                    task_id, workflow_id, datetime.utcnow().isoformat())
                await self.redis.zrem(timeouts_key, raw)   # after: a crash before it repeats the check
                if outcome == -2:
                    await run_guard.refused(self.redis, "signal_timeout", workflow_id, "gone or archived")
                if outcome != 1:
                    continue            # signalled meanwhile, cancelled (stays cancelled), or run closed
                logger.warning(f"Signal timeout for task {task_id} in workflow {workflow_id}")
                await self.event_store.store_event(
                    event_type=EventType.SIGNAL_TIMEOUT,
                    workflow_id=workflow_id,
                    task_id=task_id,
                    level=EventLevel.IMPORTANT,
                    data={'error': 'Signal wait timed out'}
                )
        except Exception as e:
            logger.error(f"Error checking signal timeouts: {e}", exc_info=True)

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