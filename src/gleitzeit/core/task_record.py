"""
What each task attempt received and how it ended - for debugging, auditing and
replaying single tasks.

- `{shard:N}:task:attempts:<task id>` is a list with one JSON entry per attempt:
  attempt number, execution id, worker, start/end, status and error.
- The input (the parameters as the handler received them, `${...}` and `inputs`
  filled in) is not copied: `get_input` reconstructs it from the stored task
  definition and the upstream results with the same resolution the
  DependencyWorker uses (core/resolution.py). Results of completed tasks never
  change, so this is exact - and large inputs (LLM contexts, documents) are not
  stored again for every task and attempt.
"""

import functools
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from .sharding import default_sharding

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
async def start_attempt(redis, workflow_id: str, task_id: str,
                        worker_id: str, execution_id: str, input_fingerprint: Optional[str] = None) -> int:
    """Record the start of an attempt. Returns the attempt number.

    An earlier attempt still "running" was interrupted - its worker stopped or
    restarted, and the task is taken up again: it is closed as `interrupted`
    (it stayed "running" in the record for good)."""
    task_key = default_sharding.get_task_key(task_id, workflow_id).encode()
    key = attempts_key(task_id, workflow_id).encode()
    last = await redis.lindex(key, -1)
    if last is not None:
        entry = json.loads(last)
        if entry.get("status") == "running":
            entry.update(status="interrupted", finished_at=datetime.utcnow().isoformat(),
                         error="interrupted - the task was taken up again (its worker stopped or restarted)")
            await redis.lset(key, -1, json.dumps(entry))
    attempt = await redis.hincrby(task_key, b"attempts", 1)
    entry = {
        "attempt": attempt,
        "execution_id": execution_id,
        "worker_id": worker_id,
        "started_at": datetime.utcnow().isoformat(),
        "status": "running",
    }
    if input_fingerprint:
        # what the handler is given, hashed when the attempt starts (core/fingerprint.py) -
        # the evidence seal compares it with the input reconstructed from the records
        entry["input_fingerprint"] = input_fingerprint
    await redis.rpush(key, json.dumps(entry))
    return attempt


@_best_effort
async def note_attempt(redis, workflow_id: str, task_id: str, **fields) -> None:
    """Add fields to the running attempt's record (the input fingerprint once
    the files the task reads are known)."""
    key = attempts_key(task_id, workflow_id).encode()
    last = await redis.lindex(key, -1)
    if last is None:
        return
    entry = json.loads(last)
    if entry.get("status") != "running":
        return
    entry.update(fields)
    await redis.lset(key, -1, json.dumps(entry))


@_best_effort
async def finish_attempt(redis, workflow_id: str, task_id: str, status: str,
                         error: Optional[str] = None, answer: Optional[str] = None) -> None:
    """Record how the latest attempt ended (completed, failed, scheduled,
    waiting, invalid_json). `answer`: the raw answer, when it is why the
    attempt did not count (no valid JSON in it)."""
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
    if answer is not None:
        entry["answer"] = answer
    await redis.lset(key, -1, json.dumps(entry))


async def get_attempts(redis, workflow_id: str, task_id: str) -> List[Dict[str, Any]]:
    return [json.loads(e) for e in await redis.lrange(attempts_key(task_id, workflow_id).encode(), 0, -1)]


async def get_input(redis, workflow_id: str, task_id: str):
    """The input of the task's attempts, reconstructed: (params or None, missing).

    `missing` lists the upstream task ids whose result is not available (then
    the reconstruction is incomplete). None if the task definition is unknown.
    """
    from . import run_graph
    from .resolution import resolve_task_parameters

    graph = await run_graph.load(redis, workflow_id)
    definition = graph.task(task_id) if graph else None
    if not definition:
        return None, []
    id_to_key = {v: k for k, v in graph.keys.items()}
    missing = []
    for dep in definition.get("dependencies", []):
        if await redis.hget(default_sharding.get_task_key(dep, workflow_id).encode(), b"result") is None:
            missing.append(id_to_key.get(dep, dep))
    task = json.loads(json.dumps(definition))     # deep copy: resolution edits params
    resolved = await resolve_task_parameters(redis, task, workflow_id)
    return resolved.get("params", {}), missing
