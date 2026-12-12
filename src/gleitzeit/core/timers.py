"""
Timers (task sleeps and retry delays) in Redis.

A timer is its metadata hash `{shard:N}:timer:metadata:<workflow>:<task>` - the
single source of truth - plus an entry in its shard's due index
`{shard:N}:timer:due` (sorted set, score = wake time, member = the metadata key).
The index only makes finding due timers cheap: the TimerWorker used to SCAN the
whole keyspace every second, 16 times (once per shard).

Nothing may get lost through the index (the old bucket design lost timers when
its secondary keys expired), so:
- metadata and index entry are written in one transaction (same shard = same
  hash slot, also in Redis Cluster);
- firing re-checks the metadata atomically and repairs stale index entries;
- `index_existing_timers` re-indexes any metadata without an entry - at worker
  start and periodically as a safety net. A missing entry only delays a timer.
"""

from typing import Dict, Union

from .sharding import default_sharding


def due_index_key(shard: int) -> str:
    return f"{{shard:{shard}}}:timer:due"


async def schedule_timer(redis, workflow_id: str, task_id: str, wake_time: float,
                         metadata: Dict[bytes, Union[bytes, str]]) -> str:
    """Store a timer and index it by wake time, atomically - only for a run that
    exists and is not archived (core/run_guard.py). Returns the metadata key,
    or None if the run is closed (nothing written)."""
    from . import run_guard
    shard = default_sharding.get_shard(workflow_id)
    key = default_sharding.get_timer_key("metadata", workflow_id, task_id)
    pending = default_sharding.get_timer_key("pending", workflow_id)
    if await run_guard.write(redis, workflow_id, [
            run_guard.hset(key, metadata),
            ("ZADD", due_index_key(shard), repr(float(wake_time)), key),
            # Per-workflow set of tasks with a pending timer (inspection/cleanup)
            ("SADD", pending, task_id)]):
        return None
    return key


async def index_existing_timers(redis) -> int:
    """Index timer metadata that has no due-index entry. Returns how many were added."""
    added = 0
    for shard in range(default_sharding.num_shards):
        index = due_index_key(shard).encode()
        async for key in redis.scan_iter(match=f"{{shard:{shard}}}:timer:metadata:*".encode(), count=1000):
            wake = await redis.hget(key, b"wake_time")
            if wake is not None:
                added += await redis.zadd(index, {key: float(wake)}, nx=True)
    return added
