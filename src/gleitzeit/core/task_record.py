"""
What each task attempt received and how it ended - for debugging, auditing and
replaying single tasks.

- The task hash gets `input`: the resolved parameters of the latest attempt, as
  the handler received them (`${...}` references and `inputs` filled in), JSON.
  Inputs above INPUT_LIMIT are not stored; `input_truncated` says so.
- `{shard:N}:task:attempts:<task id>` is a list with one JSON entry per attempt: attempt
  number, execution id, worker, start/end, status and error.

Results stay where they were (the task hash `result`).
"""

import functools
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from .sharding import default_sharding

INPUT_LIMIT = 256 * 1024  # bytes of JSON per attempt

logger = logging.getLogger(__name__)


def _best_effort(func):
    """Recording must never change a task's outcome: log and carry on."""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            logger.error(f"Recording task attempt failed ({func.__name__}): {e}", exc_info=True)
            return None
    return wrapper


def attempts_key(task_id: str, workflow_id: str) -> str:
    # Own namespace on the task's shard: not under task:status:*, which code
    # scans expecting task hashes
    return f"{{shard:{default_sharding.get_shard(workflow_id)}}}:task:attempts:{task_id}"


@_best_effort
async def start_attempt(redis, workflow_id: str, task_id: str, params: Dict[str, Any],
                        worker_id: str, execution_id: str) -> int:
    """Record the start of an attempt with its input. Returns the attempt number."""
    task_key = default_sharding.get_task_key(task_id, workflow_id).encode()
    attempt = await redis.hincrby(task_key, b"attempts", 1)
    encoded = json.dumps(params, default=str)
    truncated = len(encoded.encode()) > INPUT_LIMIT
    await redis.hset(task_key, mapping={
        b"input": b"" if truncated else encoded.encode(),
        b"input_truncated": b"1" if truncated else b"0",
    })
    await redis.rpush(attempts_key(task_id, workflow_id).encode(), json.dumps({
        "attempt": attempt,
        "execution_id": execution_id,
        "worker_id": worker_id,
        "started_at": datetime.utcnow().isoformat(),
        "status": "running",
        "input_bytes": len(encoded.encode()),
    }))
    return attempt


@_best_effort
async def finish_attempt(redis, workflow_id: str, task_id: str, status: str,
                         error: Optional[str] = None) -> None:
    """Record how the latest attempt ended (completed, failed, scheduled, waiting)."""
    key = attempts_key(task_id, workflow_id).encode()
    last = await redis.lindex(key, -1)
    if last is None:
        return
    entry = json.loads(last)
    if entry.get("status") != "running":
        return  # already finished (e.g. a redelivered message)
    entry.update(status=status, finished_at=datetime.utcnow().isoformat())
    if error:
        entry["error"] = error[:4000]
    await redis.lset(key, -1, json.dumps(entry))


async def get_attempts(redis, workflow_id: str, task_id: str) -> List[Dict[str, Any]]:
    return [json.loads(e) for e in await redis.lrange(attempts_key(task_id, workflow_id).encode(), 0, -1)]


async def get_input(redis, workflow_id: str, task_id: str):
    """(input or None, truncated) of the latest attempt."""
    raw, truncated = await redis.hmget(default_sharding.get_task_key(task_id, workflow_id).encode(),
                                       [b"input", b"input_truncated"])
    if truncated == b"1":
        return None, True
    return (json.loads(raw) if raw else None), False
