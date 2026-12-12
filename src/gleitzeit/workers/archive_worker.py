"""
ArchiveWorker: moves finished runs from Redis into the archive (core/archive.py)
and keeps the work streams from growing forever.

Every `archive.interval_seconds`:
- runs finished longer ago than `archive.keep_in_redis_days` (completed / failed)
  are written to the archive and removed from Redis (found via the finished
  index - no SCAN);
- stream entries older than `archive.keep_stream_entries_days` are trimmed -
  only up to the oldest entry any consumer group still needs (pending or not
  yet delivered), so no message is lost;
- once a day, archived runs older than `archive.keep_in_archive_days` are
  retired (0 = never) - hidden and refused, their content kept - and
  unreferenced content is reported (gc/report.json); nothing is deleted.

Continuously (within seconds of a commit): each run-graph commit is backed up
from the outbox to the archive store - its objects and the run's ref
(core/commits.py, core/archive.backup_commit); acknowledged after the write.
"""

import asyncio
import logging
import time
from typing import Dict, List

from .base import BaseWorker, WorkerConfig
from ..core import commits
from ..core.archive import (archive_now, archive_settings, backup_commit, collect_garbage, get_archive,
                            index_finished_runs, runs_due)
from ..core.run_index import backfill_archived, backfill_live, index_summaries, trim_summaries
from ..core.sharding import default_sharding

logger = logging.getLogger(__name__)

# Work streams (per shard) whose old, fully processed entries are trimmed
TRIMMED_STREAMS = ("workflow:load", "workflow:submitted", "workflow:completed", "workflow:failed",
                   "workflow:cancelled", "workflow:resume", "workflow:tasks_added", "task:ready",
                   "task:completed",
                   "task:failed", "task:permanently_failed", "task:cancelled", "task:blocked",
                   "signal:waiting", "objects:outbox")


def _id_tuple(entry_id: bytes) -> tuple:
    ms, _, seq = entry_id.decode().partition("-")
    return int(ms), int(seq or 0)


async def trim_stream(redis, key: bytes, cutoff_ms: int) -> int:
    """Remove entries older than cutoff_ms that every consumer group is done with."""
    min_id = (cutoff_ms, 0)
    try:
        groups = await redis.xinfo_groups(key)
    except Exception:
        return 0  # stream does not exist
    for group in groups:
        name = group["name"]
        # not yet delivered to this group: everything after last-delivered-id
        last = group.get("last-delivered-id") or b"0-0"
        last = last if isinstance(last, bytes) else str(last).encode()
        ms, seq = _id_tuple(last)
        min_id = min(min_id, (ms, seq + 1))
        # delivered but not acknowledged
        pending = await redis.xpending(key, name)
        if pending and pending.get("pending"):
            oldest = pending["min"]
            oldest = oldest if isinstance(oldest, bytes) else str(oldest).encode()
            min_id = min(min_id, _id_tuple(oldest))
    return await redis.xtrim(key, minid=f"{min_id[0]}-{min_id[1]}", approximate=False)


class ArchiveWorker(BaseWorker):
    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        self.settings = archive_settings()
        self.interval = self.settings["interval_seconds"]
        self.stream_days = float(self.settings.get("keep_stream_entries_days", 1))
        self._last_gc = 0.0

    async def on_initialize(self):
        pass   # nothing to set up: the archive is opened lazily (core/archive.get_archive)

    def get_base_streams(self) -> List[str]:
        return []   # periodic work, no stream input

    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        return True

    async def _backfill_checks(self):
        """The checks of recent runs that finished before they existed (core/run_checks.backfill)."""
        from ..core.run_checks import backfill
        try:
            done = await backfill(self.redis)
            if done:
                logger.info(f"Computed the checks of {done} finished run(s) from before checks existed")
        except Exception as e:
            logger.warning(f"Could not compute the checks of earlier runs: {e}")

    async def run(self):
        self._running = True
        heartbeat = asyncio.create_task(self._heartbeat_loop())
        archive = get_archive()
        if archive is None:
            logger.info("Archive disabled (archive.enabled: false) - only trimming streams")
        backup = asyncio.create_task(self._backup_loop(archive)) if archive is not None else None
        if archive is not None:
            from ..core import archive_health
            warning = archive_health.retention_warning(self.settings)
            if warning:
                logger.warning(warning)
            try:
                if not await archive_health.check_store(self.redis, archive):
                    logger.error(archive_health.backend_finding(self.settings, False)[1])
            except Exception as e:
                logger.warning(f"The archive storage could not be checked: {e}")
        try:
            indexed = await index_finished_runs(self.redis)
            if indexed:
                logger.info(f"Indexed {indexed} finished run(s) from before the finished index")
            listed = await backfill_live(self.redis)
            if archive is not None:
                listed += await backfill_archived(self.redis, archive, self.settings["keep_run_summaries_days"])
            await index_summaries(self.redis)
            if listed:
                logger.info(f"Indexed {listed} run(s) for listing")
            checking = asyncio.create_task(self._backfill_checks())   # in the background, alongside the rounds
            while self._running:
                try:
                    await self.run_once(archive)
                except Exception as e:
                    logger.error(f"Archive round failed: {e}", exc_info=True)
                    await self.log_worker_error("archive_round", e)
                await self.sleep_unless_stopped(self.interval)
        finally:
            self._running = False
            heartbeat.cancel()
            if backup is not None:
                backup.cancel()
            await self._cleanup()

    async def _backup_loop(self, archive) -> None:
        """Back up run-graph commits from the outbox (at least once; objects are
        content-addressed, so a repeated write is harmless)."""
        keys = [f"{{shard:{s}}}:{commits.OUTBOX}".encode() for s in range(default_sharding.num_shards)]
        for key in keys:
            try:
                await self.redis.xgroup_create(key, commits.OUTBOX_GROUP, id="0", mkstream=True)
            except Exception as e:
                if "BUSYGROUP" not in str(e):
                    raise
        consumer = self.config.worker_id
        while self._running:
            try:
                batches = []
                # taken but never acknowledged (a worker stopped halfway)
                for key in keys:
                    claimed = await self.redis.xautoclaim(key, commits.OUTBOX_GROUP, consumer,
                                                          min_idle_time=60_000, start_id="0-0", count=100)
                    if claimed and claimed[1]:
                        batches.append((key, claimed[1]))
                fresh = await self.redis.xreadgroup(commits.OUTBOX_GROUP, consumer, {k: ">" for k in keys},
                                                    count=100, block=2000)
                batches += [(key, entries) for key, entries in fresh or []]
                for key, entries in batches:
                    for entry_id, fields in entries:
                        await self._backup_entry(archive, key, entry_id, fields)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"History backup failed (retried): {e}", exc_info=True)
                await self.sleep_unless_stopped(5)

    async def _backup_entry(self, archive, key, entry_id, fields) -> None:
        text = lambda v: v.decode() if isinstance(v, bytes) else str(v)
        if b"seal_version" in fields:                      # an evidence seal (core/evidence.py)
            from ..core.evidence import anchor
            await anchor(self.redis, archive, text(fields.get(b"workflow_id")), int(text(fields[b"seal_version"])))
            await self.redis.xack(key, commits.OUTBOX_GROUP, entry_id)
            return
        workflow_id, address = text(fields.get(b"workflow_id")), text(fields.get(b"commit"))
        await backup_commit(self.redis, archive, workflow_id, address, int(text(fields.get(b"version", b"0"))))
        await self.redis.xack(key, commits.OUTBOX_GROUP, entry_id)

    async def run_once(self, archive=None, now=None) -> Dict[str, int]:
        now = now or time.time()
        archived = 0
        if archive is not None:
            # runs an archiver committed and did not finish (it died, was paused,
            # lost Redis): published and purged now - safe to repeat
            from ..core.archive_protocol import recover
            recovered = await recover(self.redis, archive)
            if recovered["completed"] or recovered["failed"]:
                logger.info(f"Archive recovery: {len(recovered['completed'])} run(s) completed, "
                            f"{len(recovered['failed'])} not: {recovered['failed']}")
            due = await runs_due(self.redis, self.settings, now)
            archived = len((await archive_now(self.redis, archive, due, owner=self.config.worker_id))["archived"])
        try:                                     # runs finished unsealed (before 0.5.5, not settled in time)
            from ..core.evidence import seal_backlog
            late = await seal_backlog(self.redis, archive=archive)
            if late:
                logger.info(f"Sealed {late} finished run(s) retrospectively")
        except Exception as e:
            logger.warning(f"Sealing earlier runs failed (tried again): {e}")

        bounded = await trim_summaries(self.redis, self.settings["keep_task_summaries_days"],
                                       self.settings["keep_run_summaries_days"], now)
        if bounded["tasks_dropped"] or bounded["unlisted"]:
            logger.info(f"Archived runs' summaries: {bounded['tasks_dropped']} without their tasks now, "
                        f"{bounded['unlisted']} no longer listed")

        trimmed = 0
        cutoff_ms = int((now - self.stream_days * 86400) * 1000)
        for shard in range(default_sharding.num_shards):
            for stream in TRIMMED_STREAMS:
                trimmed += await trim_stream(self.redis, f"{{shard:{shard}}}:{stream}".encode(), cutoff_ms)

        if archive is not None and now - self._last_gc > 86400:
            self._last_gc = now
            gc = await collect_garbage(archive, now, self.redis)
            u = gc.get("unreferenced") or {}
            if gc["runs"] or any(u.values()):
                logger.info(f"Archive: {gc['runs']} run(s) retired (logically - content kept); unreferenced, "
                            f"kept: {u.get('manifests', 0)} manifest(s), {u.get('blobs', 0)} blob(s), "
                            f"{u.get('objects', 0)} object(s)")
        if archived or trimmed:
            logger.info(f"Archived {archived} run(s), trimmed {trimmed} stream entries")
        return {"archived": archived, "trimmed": trimmed}
