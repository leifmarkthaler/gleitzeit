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
  are always in flight: the drain skips those (they stay pending until they are
  acknowledged), so a message is never processed twice concurrently.

- Messages held by a dead consumer (no worker registry entry, i.e. no heartbeat
  for 60s, and idle for at least CLAIM_MIN_IDLE_MS) are XCLAIMed by a live worker
  of the same group and then processed through the same own-pending path. Live
  consumers' messages are never claimed - they may still be working on them.

- A message delivered more than MAX_DELIVERIES times is a poison message: it is
  copied to the dead letter stream and ACKed so it stops blocking.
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
        """Re-process this consumer's pending messages - except those in `skip`
        (running right now: pending until they are acknowledged).

        Returns the number of messages handed to processing.
        """
        self._own_pending_due = False
        self._own_pending_checked_at = now
        group = self.config.consumer_group.encode()
        consumer = self.config.worker_id.encode()
        handled = 0

        for stream_key in self.get_stream_patterns().keys():
            # 1. Poison messages: delivered too often -> dead letter queue + ACK
            await self._dead_letter_exhausted(stream_key, group, consumer)

            # 2. Re-read everything still pending for us, page by page
            last_id = b"0"
            while self._running:
                try:
                    result = await self.redis.xreadgroup(
                        group, consumer, {stream_key: last_id}, count=self.PENDING_BATCH
                    )
                except Exception as e:
                    if "NOGROUP" in str(e):
                        break  # group not created yet - nothing pending
                    raise
                entries = result[0][1] if result else []
                if not entries:
                    break
                tasks = []
                for msg_id, data in entries:
                    last_id = msg_id
                    if (msg_id.decode() if isinstance(msg_id, bytes) else msg_id) in skip:
                        continue                  # running right now
                    if not data:
                        # Entry was deleted from the stream (XDEL/trim) - just ACK it
                        await self.redis.xack(stream_key, group, msg_id)
                        continue
                    tasks.append(self._process_with_semaphore(
                        stream_key.decode(), msg_id.decode(), data))
                if tasks:
                    handled += len(tasks)
                    await asyncio.gather(*tasks, return_exceptions=True)
                if len(entries) < self.PENDING_BATCH:
                    break

        if handled:
            logger.info(f"{self.config.worker_id}: re-processed {handled} pending message(s)")
        return handled

    async def _dead_letter_exhausted(self, stream_key: bytes, group: bytes, consumer: bytes):
        pending = await self._xpending_range(stream_key, group, consumer=consumer)
        for msg_id, _consumer, _idle, deliveries in pending:
            if deliveries < self.MAX_DELIVERIES:
                continue
            data = await self._read_entry(stream_key, msg_id)
            await self._emit_to_dead_letter_queue(
                stream_key.decode(), msg_id.decode(), data or {},
                f"Gave up after {deliveries} deliveries")
            await self.redis.xack(stream_key, group, msg_id)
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
                              min_idle_ms: int = 0) -> List[tuple]:
        """[(msg_id, consumer, idle_ms, deliveries)] from XPENDING's extended form."""
        args = [b"XPENDING", stream_key, group]
        if min_idle_ms:
            args += [b"IDLE", str(min_idle_ms).encode()]
        args += [b"-", b"+", str(self.PENDING_BATCH).encode()]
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

    async def _read_entry(self, stream_key: bytes, msg_id: bytes) -> Optional[Dict]:
        rows = await self.redis.xrange(stream_key, min=msg_id, max=msg_id, count=1)
        if not rows:
            return None
        return {
            (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in rows[0][1].items()
        }
