"""
Pending message recovery for Gleitzeit workers.

Delivery model (Redis Streams consumer groups, at-least-once):

- A worker reads new messages with XREADGROUP ">" and ACKs a message only after
  process_message() returned True. Until then the message stays in the worker's
  pending entries list (PEL) under its consumer name (= worker_id, which is stable
  across restarts, e.g. "task_execution-0").

- Own pending messages are re-read with XREADGROUP "0" (which returns only this
  consumer's PEL, never new messages):
    * at startup - this picks up whatever the previous run of the same worker was
      holding when it stopped or was killed (e.g. a task interrupted at shutdown);
    * every OWN_PENDING_INTERVAL seconds - retries messages whose processing
      returned False or raised.
  Messages are processed continuously (up to max_concurrent at a time), so some
  are always in flight: the drain leaves those alone - identified by (stream,
  message id), as one worker reads several shard streams - so a message is never
  processed twice concurrently, and a long-running one is neither re-delivered
  (its delivery count stays), nor dead-lettered, nor ACKed before it finishes.
  The own PEL is listed with XPENDING (all pages) and only the other entries are
  re-read, by id (XCLAIM to this consumer, which counts the delivery). The list
  can be stale - another worker may take an entry over meanwhile - so each
  entry is checked and acted on in one atomic step (a Lua script): claimed,
  dead-lettered or ACKed only while this consumer still owns it; an entry that
  changed hands is left alone.

- Messages held by a dead consumer (no worker registry entry, i.e. no heartbeat
  for 60s, and idle for at least CLAIM_MIN_IDLE_MS) are XCLAIMed by a live worker
  of the same group and then processed through the same own-pending path. Live
  consumers' messages are never claimed - they may still be working on them.

- A message delivered MAX_DELIVERIES times and not in flight is a poison message:
  it is copied to the dead letter stream and ACKed so it stops blocking.
"""

import asyncio
import logging
from typing import Dict, List, Optional, Set
from ..core.worker_registry import is_alive, list_workers

logger = logging.getLogger(__name__)


class PendingRecoveryMixin:
    """Mixin for BaseWorker: re-process own pending messages and adopt dead workers' ones."""

    OWN_PENDING_INTERVAL = 30.0   # seconds between re-reads of the own PEL
    RECOVERY_INTERVAL = 30.0      # seconds between dead-consumer scans
    CLAIM_MIN_IDLE_MS = 60_000    # only claim messages idle at least this long
    MAX_DELIVERIES = 5            # after this many deliveries -> dead letter queue
    PENDING_BATCH = 100

    # The own-pending drain acts on an entry only while this consumer owns it:
    # ownership is checked and acted on in one atomic step (a script), never as
    # a read followed by a separate claim - another worker may take an entry
    # over between the listing and the action (GPT-45).
    #   KEYS[1] stream; ARGV group, consumer, max deliveries, ids...
    #   -> per id: {"not_owned", id} | {"deleted", id} | {"claimed", id, fields}
    #              | {"exhausted", id, deliveries, fields}
    CLAIM_OWN_SCRIPT = b"""
local out = {}
local group, me, max = ARGV[1], ARGV[2], tonumber(ARGV[3])
for i = 4, #ARGV do
  local id = ARGV[i]
  local p = redis.call('XPENDING', KEYS[1], group, id, id, 1, me)
  if #p == 0 then
    out[#out + 1] = {'not_owned', id}
  else
    local deliveries = tonumber(p[1][4])
    local rows = redis.call('XRANGE', KEYS[1], id, id)
    if deliveries >= max then
      redis.call('XCLAIM', KEYS[1], group, me, 0, id, 'JUSTID')
      if #rows == 0 then
        out[#out + 1] = {'exhausted', id, tostring(deliveries)}
      else
        out[#out + 1] = {'exhausted', id, tostring(deliveries), rows[1][2]}
      end
    elseif #rows == 0 then
      redis.call('XACK', KEYS[1], group, id)
      out[#out + 1] = {'deleted', id}
    else
      redis.call('XCLAIM', KEYS[1], group, me, 0, id)
      out[#out + 1] = {'claimed', id, rows[1][2]}
    end
  end
end
return out
"""
    #   KEYS[1] stream; ARGV group, consumer, id -> 1 if ACKed, 0 if not owned
    ACK_OWN_SCRIPT = b"""
local p = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1, ARGV[2])
if #p == 0 then return 0 end
return redis.call('XACK', KEYS[1], ARGV[1], ARGV[3])
"""

    # ------------------------------------------------------------------ lifecycle

    async def start_recovery_task(self):
        """Start the background task that adopts messages of dead consumers."""
        # Drain our own PEL before reading anything new
        self._own_pending_due = True
        if not hasattr(self, '_recovery_task'):
            self._recovery_task = asyncio.create_task(self._recovery_loop())
            logger.info(f"Started pending recovery for {self.config.worker_id}")

    async def stop_recovery_task(self):
        if hasattr(self, '_recovery_task'):
            self._recovery_task.cancel()
            try:
                await self._recovery_task
            except asyncio.CancelledError:
                pass
            del self._recovery_task

    async def _recovery_loop(self):
        while self._running:
            try:
                await asyncio.sleep(self.RECOVERY_INTERVAL)
                await self.recover_pending_messages()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Error in pending recovery loop: {e}", exc_info=True)

    def own_pending_due(self, now: float) -> bool:
        """Whether the main loop should drain the own PEL before the next read."""
        last = getattr(self, '_own_pending_checked_at', None)
        return getattr(self, '_own_pending_due', True) or last is None or now - last >= self.OWN_PENDING_INTERVAL

    # ------------------------------------------------------------------ own PEL

    async def drain_own_pending(self, now: float, skip=frozenset()) -> int:
        """Re-process this consumer's pending messages - except those in `skip`,
        a set of (stream, message id) running right now: they are pending until
        they are acknowledged, and the drain must not touch them - no dead
        letter, no ACK, no re-read (a re-read raises the delivery count).

        Returns the number of messages handed to processing.
        """
        self._own_pending_due = False
        self._own_pending_checked_at = now
        group = self.config.consumer_group.encode()
        consumer = self.config.worker_id.encode()
        handled = 0

        for stream_key in self.get_stream_patterns().keys():
            stream = stream_key.decode()
            # The own PEL, every page, without the running entries. Listing with
            # XPENDING changes neither delivery counts nor idle times. The list
            # may be stale by the time it is used: another worker can take an
            # entry over in between - so every action below re-checks, in one
            # atomic step with the action, that this consumer still owns it.
            ids = [msg_id for msg_id, _c, _idle, _n in await self._own_pending(stream_key, group, consumer)
                   if (stream, msg_id.decode()) not in skip]   # skip: running right now

            for i in range(0, len(ids), self.PENDING_BATCH):
                if not self._running:
                    break
                outcomes = await self.redis.eval(
                    self.CLAIM_OWN_SCRIPT, 1, stream_key, group, consumer,
                    str(self.MAX_DELIVERIES).encode(), *ids[i:i + self.PENDING_BATCH]) or []
                tasks = []
                for outcome in outcomes:
                    kind, msg_id = outcome[0], outcome[1]
                    if kind == b"claimed":
                        # 2. Re-read by id: the claim counts the delivery (so a
                        #    failing message still reaches MAX_DELIVERIES)
                        data = _fields(outcome[2])
                        tasks.append(self._process_with_semaphore(stream, msg_id.decode(), data))
                    elif kind == b"exhausted":
                        # 1. Poison message: delivered too often -> dead letter queue + ACK
                        await self._dead_letter(stream_key, group, msg_id, int(outcome[2]),
                                                _fields(outcome[3]) if len(outcome) > 3 else None)
                    # b"deleted": gone from the stream, ACKed by the script;
                    # b"not_owned": changed hands (or was ACKed) - left alone
                if tasks:
                    handled += len(tasks)
                    await asyncio.gather(*tasks, return_exceptions=True)

        if handled:
            logger.info(f"{self.config.worker_id}: re-processed {handled} pending message(s)")
        return handled

    async def _own_pending(self, stream_key: bytes, group: bytes, consumer: bytes) -> List[tuple]:
        """This consumer's whole PEL on the stream, page by page (a page full of
        running entries does not hide the ones after it)."""
        rows, start = [], b"-"
        while True:
            page = await self._xpending_range(stream_key, group, consumer=consumer, start=start)
            rows += page
            if len(page) < self.PENDING_BATCH:
                return rows
            start = b"(" + page[-1][0]

    async def _dead_letter(self, stream_key: bytes, group: bytes, msg_id: bytes, deliveries: int,
                           data: Optional[Dict] = None):
        """Copy an exhausted entry to the dead letter queue, then ACK it - only if
        this consumer still owns it (the script claimed it without counting a
        delivery, which also resets its idle time, so no dead-consumer scan takes
        it in between; the ACK checks ownership again anyway)."""
        await self._emit_to_dead_letter_queue(
            stream_key.decode(), msg_id.decode(), _decoded(data) if data else {},
            f"Gave up after {deliveries} deliveries")
        acked = await self.redis.eval(self.ACK_OWN_SCRIPT, 1, stream_key, group,
                                      self.config.worker_id.encode(), msg_id)
        if not acked:
            logger.warning(f"{self.config.worker_id}: dead-lettered message {msg_id.decode()} on "
                           f"{stream_key.decode()} changed hands before its ACK - left pending")
            return
        logger.warning(
            f"{self.config.worker_id}: message {msg_id.decode()} on {stream_key.decode()} "
            f"moved to dead letter queue after {deliveries} deliveries")

    # ------------------------------------------------------------------ dead consumers

    async def recover_pending_messages(self) -> int:
        """Claim pending messages of dead consumers in our groups.

        Claimed messages land in our PEL; the main loop processes them on its next
        own-pending drain. Returns the number of messages claimed.
        """
        live = await self._live_consumers()
        group = self.config.consumer_group.encode()
        me = self.config.worker_id.encode()
        total = 0

        for stream_key in self.get_stream_patterns().keys():
            try:
                pending = await self._xpending_range(
                    stream_key, group, min_idle_ms=self.CLAIM_MIN_IDLE_MS)
            except Exception as e:
                if "NOGROUP" not in str(e):
                    logger.error(f"XPENDING failed on {stream_key.decode()}: {e}")
                continue

            ids = []
            for msg_id, consumer, _idle, _n in pending:
                if consumer != me and not await self._consumer_alive(consumer.decode(), live):
                    ids.append(msg_id)
            if not ids:
                continue

            claimed = await self.redis.execute_command(
                b"XCLAIM", stream_key, group, me, str(self.CLAIM_MIN_IDLE_MS).encode(),
                *ids, b"JUSTID")
            n = len(claimed or [])
            if n:
                total += n
                logger.info(f"{self.config.worker_id}: claimed {n} message(s) of dead "
                            f"consumers on {stream_key.decode()}")

        if total:
            self._own_pending_due = True  # process them on the next loop iteration
        return total

    async def _live_consumers(self) -> Set[str]:
        """worker_ids of live workers, from the registry index (no keyspace SCAN)."""
        return {w.get("worker_id") for w in await list_workers(self.redis)}

    async def _consumer_alive(self, consumer: str, live: Set[str]) -> bool:
        """Is this consumer's worker alive? The index answers for live ones; for any
        other the registry entry itself decides (consumers of a group are workers
        of our type), so a lost index entry never gets a live worker's messages
        claimed."""
        if consumer in live:
            return True
        alive = await is_alive(self.redis, self.config.worker_type, consumer)
        if alive:
            live.add(consumer)
        return alive

    # ------------------------------------------------------------------ helpers

    async def _xpending_range(self, stream_key: bytes, group: bytes,
                              consumer: Optional[bytes] = None,
                              min_idle_ms: int = 0, start: bytes = b"-") -> List[tuple]:
        """[(msg_id, consumer, idle_ms, deliveries)] from XPENDING's extended form."""
        args = [b"XPENDING", stream_key, group]
        if min_idle_ms:
            args += [b"IDLE", str(min_idle_ms).encode()]
        args += [start, b"+", str(self.PENDING_BATCH).encode()]
        if consumer is not None:
            args.append(consumer)
        try:
            rows = await self.redis.execute_command(*args)
        except Exception as e:
            if "NOGROUP" in str(e):
                return []
            raise
        out = []
        for row in rows or []:
            if isinstance(row, dict):  # some redis-py versions parse into dicts
                out.append((row['message_id'], row['consumer'],
                            int(row['time_since_delivered']), int(row['times_delivered'])))
            else:
                out.append((row[0], row[1], int(row[2]), int(row[3])))
        return out


def _fields(flat) -> Dict:
    """A stream entry's flat [field, value, ...] list as a dict (bytes as Redis gave them)."""
    if isinstance(flat, dict):
        return flat
    return dict(zip(flat[::2], flat[1::2]))


def _decoded(data: Dict) -> Dict:
    return {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in data.items()}
