"""
The worker registry: which workers are alive, and their details.

Each worker keeps its entry `{shard:0}:worker:registry:<type>:<id>` (a hash: type,
id, host, pid, shards, ...; 60s TTL) fresh with every heartbeat. That entry is the
source of truth: a worker is alive exactly while it exists.

The heartbeat also records the entry in the index `{shard:0}:workers:alive`
(sorted set: registry key -> time of the last heartbeat), so "which workers are
alive?" needs no keyspace SCAN (it used to run every 30s in every worker, at a
cost proportional to all keys in Redis). The index only lists candidates: every
read checks the entries themselves and drops what has gone. A worker missing from
the index (e.g. the index was lost) reappears with its next heartbeat; code that
acts on "this worker is dead" checks the entry itself (`is_alive`).
"""

import time
from typing import Any, Dict, List, Optional

ALIVE_INDEX = "{shard:0}:workers:alive"
HEARTBEAT_TTL = 60  # seconds; the registry entry expires this long after the last heartbeat

# The last entry of every worker, kept a day after its last heartbeat: a worker
# whose entry expired is gone for the registry - but its process may still be
# there, stopped by a signal (SIGSTOP, a debugger, a suspended terminal job).
# Such a worker counted as "running" in serve and vanished from `ps` after 60 s
# while it made no progress (found 2026-12-11: a benchmark's workers sat stopped
# for over an hour). The last entry is how `ps` finds it again (frozen_workers).
SEEN_INDEX = "{shard:0}:workers:seen"
SEEN_TTL = 24 * 3600


def node_id() -> str:
    """This machine's name in worker ids: GLEITZEIT_NODE_ID, else the host name.

    Worker ids are the Redis consumer names; two machines sharing a Redis must
    not use the same ones - a worker re-reads its own pending messages, and
    would re-run those the other machine's worker is still processing."""
    import os
    import re
    import socket
    raw = os.environ.get("GLEITZEIT_NODE_ID") or (socket.gethostname() or "local").split(".")[0]
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def make_worker_id(worker_type: str, index: int, node: Optional[str] = None) -> str:
    """`task_execution-0@<node>` - stable across restarts on one machine (a
    restarted worker picks up its own pending messages), distinct between
    machines."""
    return f"{worker_type}-{index}@{node or node_id()}"


def worker_type_of(worker_id: str) -> str:
    """`task_execution-0@host-1` -> `task_execution` (host names may contain '-')."""
    return worker_id.split("@", 1)[0].rsplit("-", 1)[0]


def registry_key(worker_type: str, worker_id: str) -> str:
    return f"{{shard:0}}:worker:registry:{worker_type}:{worker_id}"


def seen_key(worker_type: str, worker_id: str) -> str:
    return f"{{shard:0}}:worker:seen:{worker_type}:{worker_id}"


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else ("" if value is None else str(value))


async def register(redis, worker_type: str, worker_id: str, info: Dict[str, Any]) -> None:
    """Write/refresh a worker's entry and index it (call on every heartbeat)."""
    key = registry_key(worker_type, worker_id).encode()
    seen = seen_key(worker_type, worker_id).encode()
    now = time.time()
    fields = {str(k).encode(): _text(v).encode() for k, v in info.items()}
    async with redis.pipeline(transaction=True) as tx:   # all on {shard:0}
        tx.hset(key, mapping=fields)
        tx.expire(key, HEARTBEAT_TTL)
        tx.zadd(ALIVE_INDEX.encode(), {key: now})
        tx.delete(seen)                                   # the last entry: this one
        tx.hset(seen, mapping={**fields, b"seen_at": str(now).encode()})
        tx.expire(seen, SEEN_TTL)
        tx.zadd(SEEN_INDEX.encode(), {seen: now})
        await tx.execute()


async def heartbeat(redis, worker_type: str, worker_id: str, started_at: str) -> None:
    """The entry of a process that is not a BaseWorker (the Redis monitor, the
    Loki exporter) - the same fields as a worker's, so `ps`, `worker list`
    and `stop` treat it alike."""
    import os
    import socket
    from datetime import datetime
    await register(redis, worker_type, worker_id, {
        "worker_type": worker_type, "worker_id": worker_id, "started_at": started_at,
        "status": "running", "host": socket.gethostname(), "pid": os.getpid(),
        "last_heartbeat": datetime.utcnow().isoformat()})


async def unregister(redis, worker_type: str, worker_id: str) -> None:
    key = registry_key(worker_type, worker_id).encode()
    seen = seen_key(worker_type, worker_id).encode()
    async with redis.pipeline(transaction=True) as tx:   # stopped on purpose: not missing
        tx.delete(key, seen)
        tx.zrem(ALIVE_INDEX.encode(), key)
        tx.zrem(SEEN_INDEX.encode(), seen)
        await tx.execute()


async def is_alive(redis, worker_type: str, worker_id: str) -> bool:
    """The authoritative check: does the worker's registry entry exist?"""
    return bool(await redis.exists(registry_key(worker_type, worker_id).encode()))


async def list_workers(redis) -> List[Dict[str, str]]:
    """Details of every live worker (decoded), each with its registry `key`."""
    index = ALIVE_INDEX.encode()
    await redis.zremrangebyscore(index, "-inf", time.time() - HEARTBEAT_TTL)
    workers = []
    for key in await redis.zrange(index, 0, -1):
        data = await redis.hgetall(key)
        if not data:
            await redis.zrem(index, key)   # unregistered/expired meanwhile
            continue
        entry = {_text(k): _text(v) for k, v in data.items()}
        entry["key"] = _text(key)
        workers.append(entry)
    return sorted(workers, key=lambda w: w.get("worker_id", ""))


def list_workers_sync(client) -> List[Dict[str, str]]:
    """list_workers for a synchronous redis client (CLI helpers)."""
    client.zremrangebyscore(ALIVE_INDEX, "-inf", time.time() - HEARTBEAT_TTL)
    workers = []
    for key in client.zrange(ALIVE_INDEX, 0, -1):
        data = client.hgetall(key)
        if not data:
            client.zrem(ALIVE_INDEX, key)
            continue
        entry = {_text(k): _text(v) for k, v in data.items()}
        entry["key"] = _text(key)
        workers.append(entry)
    return sorted(workers, key=lambda w: w.get("worker_id", ""))


FROZEN = "frozen"


def process_state(info: Dict[str, str]) -> Optional[str]:
    """What a worker's process is doing, seen from this machine: "frozen"
    (stopped by a signal - it exists but runs nothing), "running", "gone", or
    None when it cannot be told (another host, no pid, no psutil)."""
    import socket
    if not info.get("pid") or info.get("host") != socket.gethostname():
        return None
    try:
        import psutil
        proc = psutil.Process(int(info["pid"]))
        if proc.status() == psutil.STATUS_ZOMBIE:
            return "gone"
        if "gleitzeit" not in " ".join(proc.cmdline()):     # the pid was reused
            return "gone"
        return FROZEN if proc.status() == psutil.STATUS_STOPPED else "running"
    except (ImportError, ValueError):
        return None
    except Exception:                                       # NoSuchProcess, AccessDenied
        return "gone"


def stopped_children() -> List[int]:
    """The processes this process started (task processes, at any depth) that
    are stopped by a signal - a task that makes no progress until its timeout."""
    try:
        import psutil
        children = psutil.Process().children(recursive=True)
    except Exception:
        return []
    stopped = []
    for child in children:
        try:                                   # each on its own: one that ended meanwhile hid all the others
            if child.status() == psutil.STATUS_STOPPED:
                stopped.append(child.pid)
        except Exception:
            continue
    return sorted(stopped)


async def frozen_workers(redis, live: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    """Workers of this machine whose process is stopped: live ones (their entry
    has not expired yet) and those whose entry expired while the process is
    still there. Each with `state: frozen`, `registered` (yes: its entry has
    not expired yet) and, for an expired one, `seen_at` (its last heartbeat, epoch)."""
    index = SEEN_INDEX.encode()
    await redis.zremrangebyscore(index, "-inf", time.time() - SEEN_TTL)
    live = await list_workers(redis) if live is None else live
    live_ids = {w.get("worker_id") for w in live}
    candidates = list(live)
    for key in await redis.zrange(index, 0, -1):
        data = await redis.hgetall(key)
        if not data:
            await redis.zrem(index, key)
            continue
        entry = {_text(k): _text(v) for k, v in data.items()}
        if entry.get("worker_id") not in live_ids:
            entry["key"] = _text(key)
            candidates.append(entry)
    frozen = []
    for entry in candidates:
        if process_state(entry) == FROZEN:
            frozen.append({**entry, "state": FROZEN,
                           "registered": "yes" if entry.get("worker_id") in live_ids else "no"})
    return sorted(frozen, key=lambda w: w.get("worker_id", ""))

