"""
GET /metrics - Prometheus text format (docs/features/monitoring.md).

Redis (core/redis_health.py: one live sample, ~25 ms), Gleitzeit's queues in
Redis (lag, pending, oldest pending per stream and consumer group), runs by
status, live workers, log lines by level and the active health conditions.
(It used to export the log counts only, as a JSON string Prometheus could
not read.)
"""

import logging

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from ..dependencies import get_redis

logger = logging.getLogger(__name__)
router = APIRouter()

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _label(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class _Lines:
    def __init__(self):
        self.lines = []

    def metric(self, name: str, help_text: str, kind: str, values):
        """values: a number, or [(labels dict, number)]."""
        self.lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
        for labels, value in (values if isinstance(values, list) else [({}, values)]):
            if value is None:
                continue
            tag = ",".join(f'{k}="{_label(v)}"' for k, v in labels.items())
            self.lines.append(f"{name}{{{tag}}} {value}" if tag else f"{name} {value}")


async def render(redis) -> str:
    from gleitzeit.core import redis_health
    from gleitzeit.core.sharding import default_sharding
    from gleitzeit.core.stateless_log_service import StatelessLogService
    from gleitzeit.core.statuses import WORKFLOW_ACTIVE, WORKFLOW_FINAL_ORDERED
    out = _Lines()
    try:
        s = await redis_health.sample(redis)
    except Exception as e:
        logger.warning(f"/metrics: Redis unreachable: {e}")
        out.metric("gleitzeit_redis_up", "1 if Redis answers", "gauge", 0)
        return "\n".join(out.lines) + "\n"
    r = s["redis"]
    out.metric("gleitzeit_redis_up", "1 if Redis answers", "gauge", 1)
    out.metric("gleitzeit_redis_latency_seconds", "round trip of a PING", "gauge", s["latency_ms"] / 1000)
    out.metric("gleitzeit_redis_memory_used_bytes", "memory Redis uses", "gauge", r["used_memory"])
    out.metric("gleitzeit_redis_memory_peak_bytes", "the most memory Redis used", "gauge", r["used_memory_peak"])
    out.metric("gleitzeit_redis_memory_max_bytes", "Redis's memory limit (0: none)", "gauge", r["maxmemory"])
    out.metric("gleitzeit_redis_keys", "keys in Redis", "gauge", r["keys"])
    out.metric("gleitzeit_redis_clients", "connected clients", "gauge", r["clients"])
    out.metric("gleitzeit_redis_ops_per_second", "commands per second", "gauge", r["ops_per_sec"])
    out.metric("gleitzeit_redis_evicted_keys_total", "keys evicted for lack of memory", "counter", r["evicted_keys"])
    out.metric("gleitzeit_redis_expired_keys_total", "keys expired", "counter", r["expired_keys"])
    out.metric("gleitzeit_redis_rejected_connections_total", "connections refused", "counter",
               r["rejected_connections"])
    out.metric("gleitzeit_redis_persistence_ok", "1 if Redis's last save succeeded", "gauge",
               int(r.get("rdb_last_status") in (None, "ok") and r.get("aof_last_write_status") in (None, "ok")))
    q = s["queues"]
    lengths = sorted({(r_["stream"], r_["length"]) for r_ in q})
    out.metric("gleitzeit_queue_length", "entries kept in a work stream (processed ones too, for a day)", "gauge",
               [({"stream": st}, n) for st, n in lengths])
    out.metric("gleitzeit_queue_lag", "entries not delivered to a consumer group yet", "gauge",
               [({"stream": r_["stream"], "group": r_["group"]}, r_["lag"]) for r_ in q])
    out.metric("gleitzeit_queue_pending", "entries delivered, not acknowledged", "gauge",
               [({"stream": r_["stream"], "group": r_["group"]}, r_["pending"]) for r_ in q])
    out.metric("gleitzeit_queue_oldest_pending_seconds", "age of the oldest unacknowledged entry", "gauge",
               [({"stream": r_["stream"], "group": r_["group"]}, r_["oldest_pending_s"]) for r_ in q])

    runs = []
    for status in list(WORKFLOW_ACTIVE) + list(WORKFLOW_FINAL_ORDERED):
        n = 0
        for shard in range(default_sharding.num_shards):
            n += await redis.zcard(f"{{shard:{shard}}}:workflows:by_status:{status}")
        runs.append(({"status": status}, n))
    out.metric("gleitzeit_runs", "runs in Redis by status (archived runs not counted)", "gauge", runs)

    try:
        from gleitzeit.core.worker_registry import list_workers
        kinds = {}
        for w in await list_workers(redis):
            kinds[w.get("worker_type", "unknown")] = kinds.get(w.get("worker_type", "unknown"), 0) + 1
        out.metric("gleitzeit_workers", "live workers by type", "gauge", [({"type": k}, n) for k, n in sorted(kinds.items())])
    except Exception as e:
        logger.debug(f"/metrics: workers: {e}")

    out.metric("gleitzeit_logs", "log lines kept in Redis by level", "gauge",
               [({"level": lvl.lower()}, await StatelessLogService.get_log_count(redis, lvl))
                for lvl in ("DEBUG", "INFO", "WARNING", "ERROR")])
    alerts = await redis_health.alerts(redis)
    out.metric("gleitzeit_redis_conditions", "health conditions active now (redis monitor)", "gauge",
               [({"level": lvl}, sum(1 for a in alerts.values() if a.get("level") == lvl))
                for lvl in ("WARNING", "ERROR")])
    return "\n".join(out.lines) + "\n"


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(redis: aioredis.Redis = Depends(get_redis)):
    """Prometheus metrics (text format) - for Prometheus / Grafana."""
    try:
        return PlainTextResponse(await render(redis), media_type=CONTENT_TYPE)
    except Exception as e:
        logger.error(f"Error generating metrics: {e}", exc_info=True)
        return PlainTextResponse("# error generating metrics\n", media_type=CONTENT_TYPE)
