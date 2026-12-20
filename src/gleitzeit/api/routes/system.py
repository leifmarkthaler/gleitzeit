"""
System monitoring and management endpoints
"""

import asyncio
import json
import os
from typing import Dict, Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
import redis.asyncio as aioredis

from ...core.sharding import default_sharding
from ..dependencies import get_redis
from ...core.run_index import counts as run_counts
from ...core.worker_commands import send_worker_command
from ...core.worker_registry import list_workers as list_registered

router = APIRouter()


EXCLUDE_SCAN = 20000      # GET /logs?exclude_label=...: at most this many entries looked at per request


# What this API supports beyond its version label - a client asks before it relies on one (an older
# server answers 404: it has none of these). Each name is documented where its feature is.
FEATURES = ("replay.require_reuse",)


@router.get("/features")
async def system_features():
    """The optional features this API holds to, e.g. `replay.require_reuse`
    (docs/features/replay.md, "Required reuse")."""
    return {"features": list(FEATURES)}


@router.get("/status")
async def system_status(
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get overall system status"""

    status = {
        "orchestrator": {},
        "workers": {},
        "queues": {},
        "shards": {}
    }

    try:
        # Check orchestrator status
        async for key in redis.scan_iter(match=b"orchestrator:*", count=100):
            if key.endswith(b":metrics"):
                metrics = await redis.hget(key, b"latest")
                if metrics:
                    status["orchestrator"]["metrics"] = json.loads(metrics.decode())

        # Check worker statuses via metrics hashes
        async for key in redis.scan_iter(match=b"{shard:*}:worker:metrics:*", count=100):
            worker_id = key.decode().split(":")[-1]
            worker_data = await redis.hgetall(key)
            if worker_data:
                status["workers"][worker_id] = {
                    k.decode(): v.decode() for k, v in worker_data.items()
                }

        # Check queue depths
        streams = {
            "workflow:load": 0,
            "workflow:submitted": 0,
            "task:ready": 0,
            "task:completed": 0
        }

        for stream_name in streams:
            total_length = 0
            for shard in range(16):  # Assuming 16 shards
                stream_key = f"{{shard:{shard}}}:{stream_name}".encode()
                length = await redis.xlen(stream_key)
                total_length += length

            status["queues"][stream_name] = total_length

        return status

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get system status: {str(e)}")


@router.get("/metrics")
async def get_metrics(
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get system metrics"""

    metrics = {
        "workflows": {
            "total": 0,
            "running": 0,
            "completed": 0,
            "failed": 0
        },
        "tasks": {
            "total": 0,
            "pending": 0,
            "running": 0,
            "completed": 0,
            "failed": 0
        }
    }

    try:
        # live runs via the run index, archived ones via counters (no SCAN)
        c = await run_counts(redis)
        metrics["workflows"]["total"] = sum(c["runs"].values())
        for key in ("running", "completed", "failed"):
            metrics["workflows"][key] = c["runs"].get(key, 0)
        metrics["tasks"]["total"] = sum(c["tasks"].values())
        for key in ("pending", "running", "completed", "failed"):
            metrics["tasks"][key] = c["tasks"].get(key, 0)
        # run-graph commits waiting for their backup to the archive store
        from ...core.commits import backup_lag
        metrics["history_backup"] = await backup_lag(redis)
        return metrics

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get metrics: {str(e)}")


@router.get("/workers")
async def list_workers(
    redis: aioredis.Redis = Depends(get_redis)
):
    """List all registered workers"""

    workers = []

    try:
        for worker_info in await list_registered(redis):
            worker_info.pop("key", None)
            workers.append(worker_info)

        return {
            "count": len(workers),
            "workers": workers
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list workers: {str(e)}")


@router.get("/metrics/workflows")
async def get_workflow_metrics(
    time_range: str = "1h",
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get workflow-specific metrics"""

    # Parse time range (simplified)
    hours = 1
    if time_range.endswith('h'):
        hours = int(time_range[:-1])
    elif time_range.endswith('d'):
        hours = int(time_range[:-1]) * 24

    status_counts: Dict[str, int] = (await run_counts(redis))["runs"]
    total = sum(status_counts.values())

    return {
        "time_range": time_range,
        "total_workflows": total,
        "by_status": status_counts,
        "active": status_counts.get("running", 0),
        "completed": status_counts.get("completed", 0),
        "failed": status_counts.get("failed", 0)
    }


@router.get("/metrics/tasks")
async def get_task_metrics(
    time_range: str = "1h",
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get task-specific metrics"""

    c = await run_counts(redis)
    status_counts: Dict[str, int] = c["tasks"]
    protocol_counts: Dict[str, int] = c["types"]
    total = sum(status_counts.values())

    return {
        "time_range": time_range,
        "total_tasks": total,
        "by_status": status_counts,
        "by_protocol": protocol_counts,
        "executing": status_counts.get("executing", 0),
        "completed": status_counts.get("completed", 0),
        "failed": status_counts.get("failed", 0)
    }


@router.get("/redis/info")
async def get_redis_info(
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get Redis server information"""

    info = await redis.info()

    return {
        "version": info.get("redis_version", "unknown"),
        "uptime_seconds": info.get("uptime_in_seconds", 0),
        "connected_clients": info.get("connected_clients", 0),
        "used_memory": info.get("used_memory_human", "0B"),
        "total_connections_received": info.get("total_connections_received", 0),
        "total_commands_processed": info.get("total_commands_processed", 0),
        "keyspace": {
            db: stats for db, stats in info.items()
            if db.startswith("db")
        }
    }


@router.get("/queues")
async def get_queue_depths(redis: aioredis.Redis = Depends(get_redis)):
    """Gleitzeit's work streams, per consumer group over all shards: `lag`
    (entries not delivered yet - waiting for a worker), `pending` (delivered,
    not acknowledged), `oldest_pending_s`, and the stream's `length` (processed
    entries are kept for a day, so the length alone says little - it was all
    this answered before)."""
    from ...core import redis_health
    rows = await redis_health.queues(redis)
    lengths = {}
    for r in rows:
        lengths[r["stream"]] = r["length"]
    # `queues` as before ({stream: length} - now per stream over all shards),
    # the consumer groups' lag and pending in `groups`
    return {"queues": lengths, "groups": rows,
            "waiting": sum(r["lag"] or 0 for r in rows), "pending": sum(r["pending"] for r in rows)}


@router.get("/redis")
async def get_redis_health(redis: aioredis.Redis = Depends(get_redis), hours: float = 48):
    """Redis's health now (a live sample: memory, latency, clients, persistence,
    the queues), the conditions active now and the monitor's history of the
    last `hours` (docs/features/monitoring.md)."""
    import time as _time
    from ...core import redis_health
    now = await redis_health.sample(redis)
    latest = await redis_health.latest(redis, max_age_s=600)
    return {"now": now, "conditions": await redis_health.alerts(redis),
            "assessment": redis_health.assess(now),
            "monitor": {"running": latest is not None,
                        "last_sample_age_s": round(_time.time() - latest["ts"] / 1000, 1) if latest else None},
            "history": await redis_health.history(redis, since_ms=int((_time.time() - hours * 3600) * 1000))}


@router.get("/logs/errors")
async def get_error_logs(
    limit: int = 100,
    offset: int = 0,
    level: str = "ERROR",
    workflow_id: Optional[str] = None,
    start_time: Optional[int] = None,
    end_time: Optional[int] = None,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get error logs from Redis using StatelessLogService"""
    from gleitzeit.core.stateless_log_service import StatelessLogService

    # Query errors using StatelessLogService
    errors = await StatelessLogService.query_errors(
        redis=redis,
        workflow_id=workflow_id,
        limit=limit,
        offset=offset,
        start_time=start_time,
        end_time=end_time
    )

    # Get total count
    total = await StatelessLogService.get_error_count(
        redis=redis,
        workflow_id=workflow_id,
        start_time=start_time,
        end_time=end_time
    )

    return {
        "errors": errors,
        "total": total,
        "limit": limit,
        "offset": offset
    }


@router.get("/logs")
async def get_logs(
    level: str = "INFO",
    workflow_id: Optional[str] = None,
    component: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    start_time: Optional[int] = None,
    end_time: Optional[int] = None,
    exclude_label: Optional[List[str]] = Query(None),
    redis: aioredis.Redis = Depends(get_redis)
):
    """
    Query logs by level with optional filters.

    Examples:
    - GET /logs?level=INFO&workflow_id=abc123
    - GET /logs?level=DEBUG&component=PythonHandler
    - GET /logs?level=WARNING&start_time=1234567890000
    - GET /logs?level=ERROR&exclude_label=test   (entries of runs with that label left out)

    With `exclude_label` the index is read in chunks until `limit` entries are
    found (at most EXCLUDE_SCAN entries looked at); `next_offset` is where to
    go on for older ones. Entries without a run are kept.
    """
    from gleitzeit.core.stateless_log_service import StatelessLogService

    # Validate level
    valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    if level.upper() not in valid_levels:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid log level. Must be one of: {valid_levels}"
        )

    from gleitzeit.core.run_index import run_names
    next_offset, runs = None, {}                    # run id -> {name, labels}, read once per request
    if exclude_label:
        excluded, logs, scanned, position = set(exclude_label), [], 0, offset
        while len(logs) < limit and scanned < EXCLUDE_SCAN:
            chunk = await StatelessLogService.query_logs(
                redis=redis, level=level.upper(), workflow_id=workflow_id, component=component,
                limit=500, offset=position, start_time=start_time, end_time=end_time)
            if not chunk:
                break
            for entry in chunk:
                position += 1
                wf = entry.get("workflow_id")
                if wf and wf not in runs:
                    runs[wf] = await run_names(redis, wf)
                if not (wf and set(runs[wf]["labels"]) & excluded):
                    logs.append(entry)
                    if len(logs) >= limit:
                        break
            scanned += len(chunk)
            if len(chunk) < 500:
                position = None if len(logs) < limit else position
                break
        next_offset = position
    else:
        # Query logs
        logs = await StatelessLogService.query_logs(
            redis=redis,
            level=level.upper(),
            workflow_id=workflow_id,
            component=component,
            limit=limit,
            offset=offset,
            start_time=start_time,
            end_time=end_time
        )

    # each entry with its run's name (a log entry carries only the id)
    for entry in logs:
        wf = entry.get("workflow_id")
        if wf:
            if wf not in runs:
                runs[wf] = await run_names(redis, wf)
            entry["workflow_name"] = runs[wf]["name"]

    # Get total count
    total = await StatelessLogService.get_log_count(
        redis=redis,
        level=level.upper(),
        workflow_id=workflow_id,
        component=component,
        start_time=start_time,
        end_time=end_time
    )

    return {
        "logs": logs,
        "level": level.upper(),
        "total": total,
        "limit": limit,
        "offset": offset,
        **({"next_offset": next_offset} if exclude_label else {}),
        "filters": {
            "workflow_id": workflow_id,
            "component": component,
            "start_time": start_time,
            "end_time": end_time,
            **({"exclude_label": exclude_label} if exclude_label else {}),
        }
    }


@router.get("/logs/workflow/{workflow_id}")
async def get_workflow_logs(
    workflow_id: str,
    level: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    redis: aioredis.Redis = Depends(get_redis)
):
    """
    Get all logs for a specific workflow.

    Returns logs from all levels (INFO, DEBUG, WARNING, ERROR)
    in chronological order, or filtered by specific level.
    """
    from gleitzeit.core.stateless_log_service import StatelessLogService

    if level:
        # Single level
        logs = await StatelessLogService.query_logs(
            redis=redis,
            level=level.upper(),
            workflow_id=workflow_id,
            limit=limit,
            offset=offset
        )
        total = await StatelessLogService.get_log_count(
            redis=redis,
            level=level.upper(),
            workflow_id=workflow_id
        )
    else:
        # All levels - query each and merge
        all_logs = []
        for log_level in ["DEBUG", "INFO", "WARNING", "ERROR"]:
            level_logs = await StatelessLogService.query_logs(
                redis=redis,
                level=log_level,
                workflow_id=workflow_id,
                limit=1000  # Get many, we'll sort and limit below
            )
            all_logs.extend(level_logs)

        # Sort by timestamp (newest first)
        all_logs.sort(key=lambda x: x.get('timestamp', 0), reverse=True)

        # Apply limit/offset
        total = len(all_logs)
        logs = all_logs[offset:offset + limit]

    return {
        "workflow_id": workflow_id,
        "logs": logs,
        "count": len(logs),
        "total": total
    }


@router.get("/logs/component/{component}")
async def get_component_logs(
    component: str,
    level: str = "INFO",
    limit: int = 100,
    offset: int = 0,
    start_time: Optional[int] = None,
    end_time: Optional[int] = None,
    redis: aioredis.Redis = Depends(get_redis)
):
    """
    Get logs for a specific component.

    Example: GET /logs/component/PythonHandler?level=DEBUG
    """
    from gleitzeit.core.stateless_log_service import StatelessLogService

    logs = await StatelessLogService.query_logs(
        redis=redis,
        level=level.upper(),
        component=component,
        limit=limit,
        offset=offset,
        start_time=start_time,
        end_time=end_time
    )

    total = await StatelessLogService.get_log_count(
        redis=redis,
        level=level.upper(),
        component=component,
        start_time=start_time,
        end_time=end_time
    )

    return {
        "component": component,
        "level": level.upper(),
        "logs": logs,
        "total": total,
        "limit": limit,
        "offset": offset
    }


@router.get("/logs/stats")
async def get_log_statistics(
    workflow_id: Optional[str] = None,
    component: Optional[str] = None,
    start_time: Optional[int] = None,
    end_time: Optional[int] = None,
    redis: aioredis.Redis = Depends(get_redis)
):
    """
    Get log statistics by level.

    Returns counts for DEBUG, INFO, WARNING, ERROR levels.
    """
    from gleitzeit.core.stateless_log_service import StatelessLogService

    stats = {}
    for level in ["DEBUG", "INFO", "WARNING", "ERROR"]:
        count = await StatelessLogService.get_log_count(
            redis=redis,
            level=level,
            workflow_id=workflow_id,
            component=component,
            start_time=start_time,
            end_time=end_time
        )
        stats[level.lower()] = count

    return {
        "stats": stats,
        "total": sum(stats.values()),
        "filters": {
            "workflow_id": workflow_id,
            "component": component,
            "start_time": start_time,
            "end_time": end_time
        }
    }


# ---------------------------------------------------------------- the System page (Overview, Storage)

def _redis_where() -> str:
    """The Redis the API uses - host and port only (no password)."""
    from urllib.parse import urlparse
    try:
        from gleitzeit.core.config_manager import load_config
        url = os.environ.get("REDIS_URL") or ((load_config() or {}).get("redis") or {}).get("url") or "redis://localhost:6379"
    except Exception:
        url = os.environ.get("REDIS_URL") or "redis://localhost:6379"
    u = urlparse(url)
    return f"{u.hostname or 'localhost'}:{u.port or 6379}"


def _archive_where(settings: Dict[str, Any]) -> Dict[str, Any]:
    if settings.get("backend") == "s3":
        s3 = settings.get("s3") or {}
        return {"backend": "s3", "endpoint": os.environ.get("GLEITZEIT_S3_ENDPOINT") or s3.get("endpoint"),
                "bucket": os.environ.get("GLEITZEIT_S3_BUCKET") or s3.get("bucket", "gleitzeit")}
    return {"backend": "filesystem", "path": settings.get("path")}


async def _archive_reachable(archive) -> Dict[str, Any]:
    try:
        await asyncio.wait_for(archive.store.exists("runs/.reachable"), timeout=5)
        return {"reachable": True}
    except Exception as e:
        return {"reachable": False, "error": str(e)[:300]}


@router.get("/overview")
async def system_overview(redis: aioredis.Redis = Depends(get_redis)):
    """The System page's Overview: is everything reachable - Redis, the archive,
    the Ollama endpoint (and its models). Counts come from the run and task lists."""
    import aiohttp
    from gleitzeit.core.archive import archive_settings, get_archive
    from gleitzeit.core.config_manager import load_config
    try:
        await redis.ping()
        redis_ok = {"reachable": True, "where": _redis_where()}
    except Exception as e:
        redis_ok = {"reachable": False, "where": _redis_where(), "error": str(e)[:300]}
    settings = archive_settings()
    archive = get_archive()
    archive_ok = {"enabled": bool(settings.get("enabled")), **_archive_where(settings)}
    if archive is not None:
        archive_ok.update(await _archive_reachable(archive))
    config = load_config() or {}
    base = (((config.get("handlers") or {}).get("ollama") or {}).get("config") or {}).get("base_url")
    ollama = {"configured": bool(base), "url": base}
    if base:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as s:
                async with s.get(base.rstrip("/") + "/api/tags") as r:
                    data = await r.json()
            ollama.update(reachable=True, models=[{"name": m.get("name"), "size": m.get("size")}
                                                  for m in data.get("models") or []])
        except Exception as e:
            ollama.update(reachable=False, error=str(e)[:200] or type(e).__name__)
    from gleitzeit import __version__
    return {"version": __version__, "redis": redis_ok, "archive": archive_ok, "ollama": ollama}


@router.get("/storage")
async def system_storage(redis: aioredis.Redis = Depends(get_redis)):
    """The System page's Storage: Redis (version, memory, keys, clients,
    persistence), the archive (backend, where, reachable, runs, blobs - count
    and size, at most 100,000 objects counted - retention, backup lag) and the
    files of runs (core/files.py - in the archive's storage, also when archiving
    runs is off: count and size)."""
    from gleitzeit.core.archive import archive_settings, get_archive
    from gleitzeit.core.commits import backup_lag
    from gleitzeit.core.run_index import archived_index_key, live_index_key
    from gleitzeit.core.sharding import default_sharding

    info = await redis.info()
    out = {"redis": {
        "where": _redis_where(), "version": info.get("redis_version"), "uptime_seconds": info.get("uptime_in_seconds"),
        "used_memory": info.get("used_memory"), "used_memory_peak": info.get("used_memory_peak"),
        "maxmemory": info.get("maxmemory") or None, "keys": await redis.dbsize(),
        "clients": info.get("connected_clients"),
        "persistence": {"rdb_last_save": info.get("rdb_last_save_time"), "rdb_changes_since": info.get("rdb_changes_since_last_save"),
                        "rdb_last_status": info.get("rdb_last_bgsave_status"), "aof": bool(info.get("aof_enabled"))}}}
    live = archived = 0
    for shard in range(default_sharding.num_shards):
        live += await redis.zcard(live_index_key(shard))
        archived += await redis.zcard(archived_index_key(shard))
    settings = archive_settings()
    archive = get_archive()
    a = {"enabled": bool(settings.get("enabled")), **_archive_where(settings),
         "runs": {"in_redis": live, "archived": archived},
         "keep_in_redis_days": settings.get("keep_in_redis_days"),
         "keep_in_archive_days": settings.get("keep_in_archive_days"),
         "keep_task_summaries_days": settings.get("keep_task_summaries_days"),
         "keep_run_summaries_days": settings.get("keep_run_summaries_days"),
         "interval_seconds": settings.get("interval_seconds")}
    try:
        a["backup"] = await backup_lag(redis)
    except Exception as e:
        a["backup"] = {"error": str(e)[:200]}
    if archive is not None:
        a.update(await _archive_reachable(archive))
        if a.get("reachable"):
            for name, prefix in (("manifests", "runs/"), ("blobs", "blobs/"), ("objects", "objects/")):
                try:
                    a[name] = await archive.store.stats(prefix)
                except Exception as e:
                    a[name] = {"error": str(e)[:200]}
    out["archive"] = a

    # the files of runs - always in the archive's storage (core/files.py)
    from gleitzeit.core import files as run_files
    f = {**_archive_where(settings), "max_file_bytes": run_files.MAX_FILE_BYTES}
    try:
        f["stored"] = await run_files.store().stats("files/")
        f["reachable"] = True
    except Exception as e:
        f.update(reachable=False, error=str(e)[:200] or type(e).__name__)
    out["files"] = f
    return out


@router.get("/resources")
async def get_resource_usage():
    """Get system resource usage"""

    import psutil

    return {
        "cpu": {
            "percent": psutil.cpu_percent(interval=None),
            "count": psutil.cpu_count()
        },
        "memory": {
            "percent": psutil.virtual_memory().percent,
            "available": psutil.virtual_memory().available,
            "total": psutil.virtual_memory().total
        },
        "disk": {
            "percent": psutil.disk_usage('/').percent,
            "free": psutil.disk_usage('/').free,
            "total": psutil.disk_usage('/').total
        }
    }


@router.get("/config")
async def get_configuration():
    """Get system configuration (sanitized)"""

    from ...core.config_manager import load_config
    CONFIG = load_config()
    serve_api = CONFIG.get("serve", {}).get("api", {})

    # Return sanitized config (remove sensitive data)
    safe_config = {
        "redis": {
            "mode": CONFIG.get("redis", {}).get("mode", "single")
        },
        "api": {
            "host": serve_api.get("host", "0.0.0.0"),
            "port": serve_api.get("port", 8000)
        },
        "auth": {"token_required": True}
    }

    return safe_config


@router.post("/workers/health-check")
async def trigger_health_check_all_workers(
    redis: aioredis.Redis = Depends(get_redis)
):
    """Trigger health check for all workers"""

    results = {}

    for worker in await list_registered(redis):
        results[worker.get("worker_id", worker["key"].rsplit(":", 1)[-1])] = True

    return {
        "results": results,
        "healthy": sum(1 for v in results.values() if v),
        "unhealthy": sum(1 for v in results.values() if not v),
        "total": len(results)
    }


async def _worker_command(redis, worker_id: str, command: str, reason: Optional[str]):
    try:
        return await send_worker_command(redis, worker_id, command, reason)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/workers/{worker_id}/restart")
async def restart_worker(worker_id: str, reason: Optional[str] = None,
                         redis: aioredis.Redis = Depends(get_redis)):
    """Restart one worker (exact id, e.g. "timer-0"): it shuts down cleanly and
    `gleitzeit serve` starts it again."""
    return await _worker_command(redis, worker_id, "restart", reason)


@router.post("/workers/{worker_id}/stop")
async def stop_worker(worker_id: str, reason: Optional[str] = None,
                      redis: aioredis.Redis = Depends(get_redis)):
    """Stop one worker (exact id, e.g. "timer-0"): it shuts down cleanly and is
    not restarted. The API and UI workers can't be stopped this way."""
    return await _worker_command(redis, worker_id, "stop", reason)


@router.post("/workers/{worker_id}/reload")
async def reload_worker(worker_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """Make one worker reload its configuration."""
    return await _worker_command(redis, worker_id, "reload", None)

