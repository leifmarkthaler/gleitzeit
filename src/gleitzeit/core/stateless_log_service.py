"""
Stateless Log Service for Gleitzeit - logs in Redis streams, sharded like the runs.

Every log line is written on ONE shard, nothing is central:

    {shard:N}:logs:<level>            one stream per shard and level (debug, info,
                                      warning, error - critical goes with error)
    {shard:N}:logs:run:<workflow_id>  a run's own lines, every level (capped)

A line of a run goes to the run's shard; a line without a run to a shard
picked by the process that writes it. Both streams of a line are written by
one Lua script (one hash slot - also in a Redis Cluster). There is no global
index: the global view is assembled when it is read - the newest entries of
every shard, merged by time (stream ids are millisecond timestamps). Reads are
rare and small, writes frequent: the cost belongs to the reads.

(Until 0.5.2 each line was two keys plus three index entries, the indexes and
the metadata on shard 0: every log line of every machine wrote to the node
holding shard 0 three times - it held 15 times the keys of any other shard -
and the indexes were never trimmed.)

Bounded, per shard, by time and by size: every write trims its level stream
to the level's retention (MINID) and to its share of the level's cap
(MAXLEN, approximate - cheap). Retention and caps: `logging.ttl.<level>`
(seconds) and `logging.max_entries.<level>` (lines in all shards together; a
run's stream: `max_entries.run`) in gleitzeit.yaml. Redis is the window for
the UI and the API; for longer or larger, export the logs (Loki:
workers/loki_exporter_worker.py, a consumer group on these streams). A run's
history is its event store (core/event_store.py), archived with the run.
"""

import json
import os
import random
import socket
import time
import uuid
from datetime import datetime
from enum import Enum
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple


class LogLevel(Enum):
    """Log levels"""
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


LEVELS = ("debug", "info", "warning", "error")          # one stream each; critical -> error

DEFAULT_TTL = {"debug": 6 * 3600, "info": 48 * 3600, "warning": 7 * 86400, "error": 30 * 86400}
DEFAULT_MAX_ENTRIES = {"debug": 50_000, "info": 200_000, "warning": 50_000, "error": 50_000, "run": 2_000}

# KEYS: the level stream[, the run's stream]. ARGV: the level stream's cap,
# its oldest id to keep (ms), its ttl, the run stream's cap, its ttl, then the
# entry's field/value pairs. Returns the level stream's entry id.
# KEYS: the shard's level stream; with a run: its log stream and its state - a
# run's own stream gets the line only while the run exists and is not archived
# (a late line created it again after the purge: criterion R2)
from .run_guard import RUN_CLOSED  # noqa: E402

_WRITE = RUN_CLOSED + """
local id = redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*', unpack(ARGV, 6))
redis.call('XTRIM', KEYS[1], 'MINID', '~', ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
if #KEYS > 1 and not run_closed(KEYS[3]) then
    redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[4], '*', unpack(ARGV, 6))
    if redis.call('TTL', KEYS[2]) < tonumber(ARGV[5]) then
        redis.call('EXPIRE', KEYS[2], ARGV[5])
    end
end
return id
"""


def _stream_level(level: str) -> str:
    level = level.lower()
    return "error" if level == "critical" else level


@lru_cache(maxsize=1)
def _logging_config() -> Dict[str, Any]:
    """The `logging` section of gleitzeit.yaml - read once per process (it was
    read again for every log line)."""
    try:
        from gleitzeit.core.config_manager import ConfigurationManager
        path = os.environ.get('GLEITZEIT_CONFIG', 'gleitzeit.yaml')
        return ConfigurationManager(path, {}).get_all_config().get('logging', {}) or {}
    except Exception:
        return {}


def retention(level: str) -> int:
    """Seconds a line of this level is kept (logging.ttl.<level>)."""
    level = _stream_level(level)
    try:
        return int((_logging_config().get("ttl") or {}).get(level, DEFAULT_TTL[level]))
    except (TypeError, ValueError):
        return DEFAULT_TTL[level]


def max_entries(kind: str) -> int:
    """Lines kept of a level in all shards together, or of one run ("run")."""
    kind = kind if kind == "run" else _stream_level(kind)
    try:
        return int((_logging_config().get("max_entries") or {}).get(kind, DEFAULT_MAX_ENTRIES[kind]))
    except (TypeError, ValueError):
        return DEFAULT_MAX_ENTRIES[kind]


def _sharding():
    from gleitzeit.core.sharding import default_sharding
    return default_sharding


def level_key(shard: int, level: str) -> str:
    return f"{{shard:{shard}}}:logs:{_stream_level(level)}"


def run_key(workflow_id: str) -> str:
    return f"{{shard:{_sharding().get_shard(workflow_id)}}}:logs:run:{workflow_id}"


@lru_cache(maxsize=1)
def _process_shard() -> int:
    """The shard for this process's lines without a run - spread over the
    shards by process, so no shard takes every system line."""
    return _sharding().get_shard(f"{socket.gethostname()}:{os.getpid()}")


def _text(v) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


def _entry(fields: Dict) -> Dict[str, Any]:
    data = fields.get(b"data", fields.get("data"))
    try:
        return json.loads(_text(data)) if data is not None else {}
    except ValueError:
        return {}


class StatelessLogService:
    """Write and read logs (see the module docstring)."""

    DEFAULT_TTL = {k.upper(): v for k, v in DEFAULT_TTL.items()}

    @staticmethod
    def _get_ttl_from_config(level: str) -> int:
        return retention(level)

    @staticmethod
    def _get_shard(workflow_id: str) -> int:
        """Get shard number for workflow_id."""
        return _sharding().get_shard(workflow_id)

    @staticmethod
    def _should_sample(sample_rate: float) -> bool:
        """Determine if this log should be recorded based on sample rate"""
        if sample_rate >= 1.0:
            return True
        if sample_rate <= 0.0:
            return False
        return random.random() < sample_rate

    # ---------------------------------------------------------------- writing

    @staticmethod
    async def _write(redis, level: str, message: str, workflow_id: Optional[str], task_id: Optional[str],
                     component: str, extra: Dict[str, Any]) -> str:
        timestamp = int(time.time() * 1000)
        log_id = f"{timestamp}-{uuid.uuid4().hex[:8]}"
        entry = {"log_id": log_id, "timestamp": timestamp, "level": level.upper(), "message": message,
                 "component": component, "workflow_id": workflow_id or "", "task_id": task_id or "", **extra}
        stream = _stream_level(level)
        shard = _sharding().get_shard(workflow_id) if workflow_id else _process_shard()
        keep = retention(stream)
        num_shards = _sharding().num_shards
        keys = [level_key(shard, stream)] + ([run_key(workflow_id), _sharding().get_workflow_key("state", workflow_id)]
                                             if workflow_id else [])
        fields = [b"log_id", log_id, b"ts", str(timestamp), b"level", entry["level"], b"component", component,
                  b"workflow_id", workflow_id or "", b"task_id", task_id or "",
                  b"data", json.dumps(entry, default=str)]
        await redis.eval(_WRITE, len(keys), *keys,
                         max(1, -(-max_entries(stream) // num_shards)), timestamp - keep * 1000, keep,
                         max_entries("run"), max(retention(lvl) for lvl in LEVELS), *fields)
        return log_id

    @staticmethod
    async def log_error(redis, message: str, workflow_id: Optional[str] = None, task_id: Optional[str] = None,
                        component: str = "system", error_type: Optional[str] = None,
                        stack_trace: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
                        ttl: Optional[int] = None) -> str:
        """Log an error. `ttl` is not used any more: retention is per level
        (logging.ttl.error). Also published on the `gleitzeit:events` channel."""
        log_id = await StatelessLogService._write(
            redis, "ERROR", message, workflow_id, task_id, component,
            {"error_type": error_type or "UnknownError", "stack_trace": stack_trace or "",
             "metadata": metadata or {}})
        try:
            await redis.publish('gleitzeit:events', json.dumps({
                'type': 'log_event', 'level': 'ERROR', 'message': message, 'workflow_id': workflow_id,
                'task_id': task_id, 'component': component, 'error_type': error_type, 'log_id': log_id,
                'timestamp': datetime.utcnow().isoformat(), 'metadata': metadata or {}}, default=str))
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to publish log to WebSocket: {e}")
        return log_id

    @staticmethod
    async def log_warning(redis, message: str, workflow_id: Optional[str] = None, task_id: Optional[str] = None,
                          component: str = "system", warning_type: Optional[str] = None,
                          metadata: Optional[Dict[str, Any]] = None, ttl: Optional[int] = None) -> str:
        return await StatelessLogService._write(
            redis, "WARNING", message, workflow_id, task_id, component,
            {"warning_type": warning_type or "", "metadata": metadata or {}})

    @staticmethod
    async def log_info(redis, message: str, workflow_id: Optional[str] = None, task_id: Optional[str] = None,
                       component: str = "system", operation: Optional[str] = None,
                       metadata: Optional[Dict[str, Any]] = None, ttl: Optional[int] = None) -> str:
        return await StatelessLogService._write(
            redis, "INFO", message, workflow_id, task_id, component,
            {"operation": operation or "", "metadata": metadata or {}})

    @staticmethod
    async def log_debug(redis, message: str, workflow_id: Optional[str] = None, task_id: Optional[str] = None,
                        component: str = "system", operation: Optional[str] = None,
                        metadata: Optional[Dict[str, Any]] = None, ttl: Optional[int] = None,
                        sample_rate: float = 1.0) -> Optional[str]:
        """A DEBUG line, optionally sampled (0.1: one in ten). None if sampled out."""
        if not StatelessLogService._should_sample(sample_rate):
            return None
        return await StatelessLogService._write(
            redis, "DEBUG", message, workflow_id, task_id, component,
            {"operation": operation or "", "metadata": metadata or {}, "sample_rate": sample_rate})

    # ---------------------------------------------------------------- reading

    @staticmethod
    async def _scan(redis, key: str, start: str, end: str, want, needed: Optional[int]) -> List[Tuple[bytes, Dict]]:
        """Entries of one stream, newest first, between start and end, that pass
        `want(fields)` - until `needed` are found (None: all)."""
        out: List[Tuple[bytes, Dict]] = []
        upper = end
        while True:
            batch = await redis.xrevrange(key.encode(), upper, start, count=500)
            if not batch:
                return out
            for entry_id, fields in batch:
                if want(fields):
                    out.append((entry_id, fields))
                    if needed is not None and len(out) >= needed:
                        return out
            if len(batch) < 500:
                return out
            upper = "(" + _text(batch[-1][0])           # exclusive: the next page (Redis >= 6.2)

    @staticmethod
    def _filter(level: str, workflow_id: Optional[str], component: Optional[str],
                start_time: Optional[int] = None, end_time: Optional[int] = None):
        levels = {"ERROR", "CRITICAL"} if _stream_level(level) == "error" else {level.upper()}
        wf = (workflow_id or "").encode()
        comp = (component or "").encode()

        def want(fields):
            if workflow_id and fields.get(b"workflow_id") != wf:
                return False
            if component and fields.get(b"component") != comp:
                return False
            if start_time or end_time:
                # the line's own time (its writer's clock) decides - the stream id is
                # Redis's clock at the write, a few ms later under load
                ts = int(_text(fields.get(b"ts") or b"0") or 0) or int(_entry(fields).get("timestamp") or 0)
                if (start_time and ts < start_time) or (end_time and ts > end_time):
                    return False
            return _text(fields.get(b"level", b"")) in levels
        return want

    CLOCK_MARGIN_MS = 5000      # stream ids vs. the writers' clocks

    @staticmethod
    def _range(start_time: Optional[int], end_time: Optional[int]) -> Tuple[str, str]:
        """The stream-id range to read: the times, widened by CLOCK_MARGIN_MS
        (the exact cut is the line's own time - _filter)."""
        m = StatelessLogService.CLOCK_MARGIN_MS
        return (str(max(0, int(start_time) - m)) if start_time else "-"), \
               (str(int(end_time) + m) if end_time else "+")

    @staticmethod
    async def query_logs(redis, level: str = "INFO", workflow_id: Optional[str] = None,
                         component: Optional[str] = None, limit: int = 100, offset: int = 0,
                         start_time: Optional[int] = None, end_time: Optional[int] = None) -> List[Dict[str, Any]]:
        """Lines of a level, newest first - of a run (its stream), of a component
        or all (the shards' level streams, merged by time). Times in ms."""
        import asyncio
        start, end = StatelessLogService._range(start_time, end_time)
        want = StatelessLogService._filter(level, workflow_id, component, start_time, end_time)
        needed = offset + limit
        if workflow_id:
            found = await StatelessLogService._scan(redis, run_key(workflow_id), start, end, want, needed)
        else:
            per_shard = await asyncio.gather(*(
                StatelessLogService._scan(redis, level_key(s, level), start, end, want, needed)
                for s in range(_sharding().num_shards)))
            found = [e for shard_entries in per_shard for e in shard_entries]
            found.sort(key=lambda e: (int(_text(e[1].get(b"ts") or b"0") or 0),
                                      tuple(int(x) for x in _text(e[0]).split("-"))), reverse=True)
        return [_entry(fields) for _, fields in found[offset:offset + limit]]

    @staticmethod
    async def get_log_count(redis, level: str = "INFO", workflow_id: Optional[str] = None,
                            component: Optional[str] = None, start_time: Optional[int] = None,
                            end_time: Optional[int] = None) -> int:
        """How many lines of a level are kept - all of them (the streams' lengths,
        cheap), or of a run, a component or a time range (counted in the window,
        which the caps bound)."""
        if not workflow_id and not component and not start_time and not end_time and \
                _stream_level(level) != "error":
            lengths = [await redis.xlen(level_key(s, level).encode()) for s in range(_sharding().num_shards)]
            return sum(lengths)
        start, end = StatelessLogService._range(start_time, end_time)
        want = StatelessLogService._filter(level, workflow_id, component, start_time, end_time)
        if workflow_id:
            return len(await StatelessLogService._scan(redis, run_key(workflow_id), start, end, want, None))
        total = 0
        for s in range(_sharding().num_shards):
            if not component and _stream_level(level) == "error" and start == "-" and end == "+":
                total += await redis.xlen(level_key(s, level).encode())       # error + critical: the whole stream
            else:
                total += len(await StatelessLogService._scan(redis, level_key(s, level), start, end, want, None))
        return total

    @staticmethod
    async def query_errors(redis, workflow_id: Optional[str] = None, limit: int = 100, offset: int = 0,
                           start_time: Optional[int] = None, end_time: Optional[int] = None) -> List[Dict[str, Any]]:
        """Error lines (and critical ones), newest first."""
        return await StatelessLogService.query_logs(redis, "ERROR", workflow_id=workflow_id, limit=limit,
                                                    offset=offset, start_time=start_time, end_time=end_time)

    @staticmethod
    async def get_error_count(redis, workflow_id: Optional[str] = None, start_time: Optional[int] = None,
                              end_time: Optional[int] = None) -> int:
        return await StatelessLogService.get_log_count(redis, "ERROR", workflow_id=workflow_id,
                                                       start_time=start_time, end_time=end_time)
