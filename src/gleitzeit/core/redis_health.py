"""
Redis health - one source for the monitor (workers/redis_monitor_worker.py),
GET /system/redis, /metrics and the UI (docs/features/monitoring.md).

    sample(redis)                        one look: Redis itself and Gleitzeit's queues in it
    assess(sample, previous, limits)     the conditions that need attention now
    record(redis, sample, conditions)    keep the sample (48 h), log what started or ended

What a sample holds:
- Redis: reachable, latency (a PING's round trip), memory (used, peak, the
  limit and the eviction policy, fragmentation), keys evicted / expired,
  rejected connections, clients, operations per second, persistence (last
  save and its status, append-only file), the slow log's length.
- Gleitzeit's queues: for every work stream of every shard and each of its
  consumer groups - the lag (entries not delivered yet), the pending ones
  (delivered, not acknowledged) and the age of the oldest pending one. A
  growing lag: the workers do not keep up; an old pending entry: one is stuck.

Conditions are logged when they start and when they end (component "redis",
in the log streams - the UI's logs, Loki), not on every sample. While Redis
cannot be reached nothing can be written to it: the monitor says so in its
own log and records the outage in Redis once it is back.
"""
import json
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .sharding import default_sharding

HISTORY_KEY = "{shard:0}:monitor:redis"            # samples (a capped stream)
ALERTS_KEY = "{shard:0}:monitor:redis:alerts"      # conditions active now: {key: {level, message, since}}

DEFAULT_LIMITS = {
    "memory_warning": 0.80,              # of maxmemory
    "memory_error": 0.95,
    "unbounded_memory_bytes": 2 * 1024 ** 3,   # no maxmemory and more than this used
    "latency_ms": 100,
    "lag": 1000,                         # entries not delivered to a group yet
    "pending_age_s": 1800,               # delivered, not acknowledged, for this long
}


def _work_streams() -> List[str]:
    from ..workers.archive_worker import TRIMMED_STREAMS
    return list(TRIMMED_STREAMS)


def _text(v):
    return v.decode() if isinstance(v, bytes) else v


def _id_ms(entry_id) -> Optional[int]:
    try:
        return int(_text(entry_id).split("-")[0])
    except (TypeError, ValueError, AttributeError):
        return None


async def queues(redis, num_shards: Optional[int] = None) -> List[Dict[str, Any]]:
    """Per work stream and consumer group, over all shards: length, lag,
    pending, the oldest pending entry's age (s)."""
    num_shards = num_shards or default_sharding.num_shards
    now_ms = int(time.time() * 1000)
    totals: Dict[tuple, Dict[str, Any]] = {}
    lengths: Dict[str, int] = {}
    for shard in range(num_shards):
        keys = [f"{{shard:{shard}}}:{s}" for s in _work_streams()]
        async with redis.pipeline(transaction=False) as pipe:
            for key in keys:
                pipe.xlen(key)
                pipe.xinfo_groups(key)
            replies = await pipe.execute(raise_on_error=False)
        pending_lookups = []
        for i, key in enumerate(keys):
            stream = key.split("}:", 1)[1]
            length, groups = replies[2 * i], replies[2 * i + 1]
            if isinstance(length, Exception) or isinstance(groups, Exception):
                continue
            lengths[stream] = lengths.get(stream, 0) + int(length or 0)
            for g in groups or []:
                g = {_text(k): _text(v) if isinstance(v, bytes) else v for k, v in g.items()}
                name = g.get("name")
                row = totals.setdefault((stream, name), {"stream": stream, "group": name, "lag": 0,
                                                         "lag_unknown": False, "pending": 0,
                                                         "oldest_pending_s": None, "consumers": 0})
                if g.get("lag") is None:
                    row["lag_unknown"] = True
                else:
                    row["lag"] += int(g["lag"])
                row["pending"] += int(g.get("pending") or 0)
                row["consumers"] = max(row["consumers"], int(g.get("consumers") or 0))
                if int(g.get("pending") or 0):
                    pending_lookups.append((key, name, row))
        for key, name, row in pending_lookups:
            try:
                summary = await redis.xpending(key, name)
            except Exception:
                continue
            first = _id_ms(summary.get("min")) if isinstance(summary, dict) else None
            if first:
                age = max(0.0, (now_ms - first) / 1000)
                row["oldest_pending_s"] = max(row["oldest_pending_s"] or 0, round(age, 1))
    rows = sorted(totals.values(), key=lambda r: (r["stream"], r["group"]))
    for r in rows:
        r["length"] = lengths.get(r["stream"], 0)
        if r["lag_unknown"]:
            r["lag"] = None                       # the group's position cannot be compared (trimmed)
        del r["lag_unknown"]
    return rows


async def sample(redis, num_shards: Optional[int] = None) -> Dict[str, Any]:
    """One look at Redis and Gleitzeit's queues in it."""
    now = time.time()
    started = time.perf_counter()
    await redis.ping()
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    info = await redis.info()
    try:
        slowlog = await redis.slowlog_len()
    except Exception:
        slowlog = None
    r = {
        "version": info.get("redis_version"), "uptime_s": info.get("uptime_in_seconds"),
        "used_memory": info.get("used_memory"), "used_memory_peak": info.get("used_memory_peak"),
        "maxmemory": info.get("maxmemory") or 0, "maxmemory_policy": info.get("maxmemory_policy"),
        "fragmentation": info.get("mem_fragmentation_ratio"),
        "clients": info.get("connected_clients"), "blocked_clients": info.get("blocked_clients"),
        "maxclients": info.get("maxclients"),
        "ops_per_sec": info.get("instantaneous_ops_per_sec"),
        "evicted_keys": info.get("evicted_keys", 0), "expired_keys": info.get("expired_keys", 0),
        "rejected_connections": info.get("rejected_connections", 0),
        "keys": sum(v.get("keys", 0) for k, v in info.items() if k.startswith("db") and isinstance(v, dict)),
        "rdb_last_status": info.get("rdb_last_bgsave_status"), "rdb_last_save": info.get("rdb_last_save_time"),
        "rdb_changes_since": info.get("rdb_changes_since_last_save"),
        "aof_enabled": bool(info.get("aof_enabled")), "aof_last_write_status": info.get("aof_last_write_status"),
        "slowlog_len": slowlog,
    }
    q = await queues(redis, num_shards)
    lags = [row["lag"] for row in q if row["lag"] is not None]
    ages = [row["oldest_pending_s"] for row in q if row["oldest_pending_s"] is not None]
    return {"ts": int(now * 1000), "at": datetime.utcfromtimestamp(now).isoformat(timespec="seconds"),
            "reachable": True, "latency_ms": latency_ms, "redis": r, "queues": q,
            "totals": {"lag": sum(lags), "pending": sum(row["pending"] for row in q),
                       "oldest_pending_s": max(ages) if ages else None}}


def _gb(n) -> str:
    return f"{(n or 0) / 1024 ** 3:.2f} GB"


def assess(s: Dict[str, Any], previous: Optional[Dict[str, Any]] = None,
           limits: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, str]]:
    """The conditions that need attention: {key: {level, message}}."""
    lim = {**DEFAULT_LIMITS, **(limits or {})}
    found: Dict[str, Dict[str, str]] = {}
    r = s["redis"]
    used, limit = r.get("used_memory") or 0, r.get("maxmemory") or 0
    if limit:
        share = used / limit
        if share >= lim["memory_error"] or share >= lim["memory_warning"]:
            found["memory"] = {"level": "ERROR" if share >= lim["memory_error"] else "WARNING",
                               "message": f"Redis memory at {share:.0%} of its limit ({_gb(used)} of {_gb(limit)})"}
        if r.get("maxmemory_policy") not in (None, "noeviction"):
            found["eviction_policy"] = {
                "level": "WARNING",
                "message": f"Redis may evict keys when full (maxmemory-policy {r['maxmemory_policy']}): runs and "
                           f"queued tasks would be lost - set maxmemory-policy noeviction"}
    elif used > lim["unbounded_memory_bytes"]:
        found["memory"] = {"level": "WARNING",
                           "message": f"Redis uses {_gb(used)} and has no memory limit (maxmemory) - it can take "
                                      f"the machine's memory and swap"}
    if s.get("latency_ms", 0) > lim["latency_ms"]:
        found["latency"] = {"level": "WARNING", "message": f"Redis answers slowly: {s['latency_ms']:.0f} ms for a PING"}
    if r.get("rdb_last_status") not in (None, "ok") or r.get("aof_last_write_status") not in (None, "ok"):
        found["persistence"] = {"level": "ERROR",
                                "message": f"Redis cannot save its data (last save: {r.get('rdb_last_status')}, "
                                           f"append-only file: {r.get('aof_last_write_status')})"}
    if previous:
        p = previous.get("redis", {})
        evicted = (r.get("evicted_keys") or 0) - (p.get("evicted_keys") or 0)
        if evicted > 0:
            found["evictions"] = {"level": "ERROR", "message": f"Redis evicted {evicted} key(s) since the last look - "
                                                              f"runs or queued tasks may be lost"}
        rejected = (r.get("rejected_connections") or 0) - (p.get("rejected_connections") or 0)
        if rejected > 0:
            found["rejected_connections"] = {"level": "WARNING",
                                             "message": f"Redis refused {rejected} connection(s) (maxclients "
                                                        f"{r.get('maxclients')})"}
    for row in s.get("queues", []):
        where = f"{row['stream']} ({row['group']})"
        if row["lag"] is not None and row["lag"] > lim["lag"]:
            found[f"lag:{row['stream']}:{row['group']}"] = {
                "level": "WARNING", "message": f"{row['lag']} entries of {where} wait for a worker - the workers "
                                               f"do not keep up, or none is running"}
        if row["oldest_pending_s"] is not None and row["oldest_pending_s"] > lim["pending_age_s"]:
            found[f"pending:{row['stream']}:{row['group']}"] = {
                "level": "WARNING", "message": f"An entry of {where} was delivered {row['oldest_pending_s'] / 60:.0f} "
                                               f"min ago and is not acknowledged - a worker may be stuck"}
    return found


def summary(s: Dict[str, Any]) -> Dict[str, Any]:
    """What the history keeps of a sample (the queues as totals)."""
    r = s["redis"]
    return {"ts": s["ts"], "latency_ms": s["latency_ms"], "used_memory": r.get("used_memory"),
            "maxmemory": r.get("maxmemory"), "clients": r.get("clients"), "ops_per_sec": r.get("ops_per_sec"),
            "keys": r.get("keys"), "evicted_keys": r.get("evicted_keys"), **s["totals"]}


async def log(redis, level: str, message: str, metadata: Optional[Dict] = None) -> None:
    from .stateless_log_service import StatelessLogService as Logs
    if level == "ERROR":
        await Logs.log_error(redis, message, component="redis", error_type="RedisHealth", metadata=metadata)
    elif level == "WARNING":
        await Logs.log_warning(redis, message, component="redis", warning_type="RedisHealth", metadata=metadata)
    else:
        await Logs.log_info(redis, message, component="redis", operation="redis_health", metadata=metadata)


async def record(redis, s: Dict[str, Any], found: Dict[str, Dict[str, str]], keep: int = 5760) -> Dict[str, list]:
    """Keep the sample (a capped stream, `keep` of them) and log conditions that
    started, changed level or ended. Returns {"started": [...], "ended": [...]}."""
    await redis.xadd(HISTORY_KEY, {"data": json.dumps(summary(s))}, maxlen=keep, approximate=True)
    active = {_text(k): json.loads(v) for k, v in (await redis.hgetall(ALERTS_KEY)).items()}
    started, ended = [], []
    for key, c in found.items():
        before = active.get(key)
        if before is None or before.get("level") != c["level"]:
            await log(redis, c["level"], c["message"], {"condition": key})
            await redis.hset(ALERTS_KEY, key, json.dumps({**c, "since": (before or {}).get("since") or s["at"]}))
            started.append(key)
        elif before.get("message") != c["message"]:
            await redis.hset(ALERTS_KEY, key, json.dumps({**c, "since": before.get("since")}))   # the numbers move
    for key, before in active.items():
        if key not in found:
            await log(redis, "INFO", f"Back to normal: {before.get('message')} (since {before.get('since')})",
                      {"condition": key, "ended": True})
            await redis.hdel(ALERTS_KEY, key)
            ended.append(key)
    return {"started": started, "ended": ended}


async def alerts(redis) -> Dict[str, Dict[str, str]]:
    return {_text(k): json.loads(v) for k, v in (await redis.hgetall(ALERTS_KEY)).items()}


async def history(redis, since_ms: Optional[int] = None, points: int = 300) -> List[Dict[str, Any]]:
    """The kept samples (summaries), oldest first, thinned to at most `points`."""
    raw = await redis.xrange(HISTORY_KEY, min=str(since_ms) if since_ms else "-")
    rows = [json.loads(_text(f[b"data"] if b"data" in f else f["data"])) for _, f in raw]
    if len(rows) > points:
        step = len(rows) / points
        rows = [rows[int(i * step)] for i in range(points)] + [rows[-1]]
    return rows


async def latest(redis, max_age_s: float = 120) -> Optional[Dict[str, Any]]:
    """The newest kept summary, if it is recent (the monitor is running)."""
    raw = await redis.xrevrange(HISTORY_KEY, count=1)
    if not raw:
        return None
    entry = json.loads(_text(raw[0][1].get(b"data") or raw[0][1].get("data")))
    return entry if time.time() * 1000 - entry["ts"] <= max_age_s * 1000 else None
