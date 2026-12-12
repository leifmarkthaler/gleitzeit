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

import contextvars
import functools
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from .sharding import default_sharding
from .run_guard import RUN_CLOSED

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


# The attempt this worker's message is running (set by start_attempt): note_attempt
# and finish_attempt act on that attempt's own entry, not on "the last one" - with
# two copies of a task overlapping (a redelivery, a lost-task retry) the last
# entry is the other copy's: it was marked completed with the wrong worker and
# input fingerprint, and the seal was built on that (audit 0.5.6, E5). Each
# message is processed in its own asyncio task, so each has its own value.
CURRENT_EXECUTION: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "gleitzeit_current_execution", default=None)

# KEYS: the attempts list, the task's state, the run's state (absent or archived:
# nothing written, -1 - criterion R5). ARGV: the new entry (JSON), its
# execution id, now, the interrupted text. Every other attempt still running is
# closed as interrupted; the attempt number counted; the entry appended - one step.
_START_ATTEMPT = RUN_CLOSED + """
if run_closed(KEYS[3]) then return -1 end
local entries = redis.call('LRANGE', KEYS[1], 0, -1)
local existing = nil
for i, raw in ipairs(entries) do
    local e = cjson.decode(raw)
    -- this execution's start, still running: the same start repeated (a later
    -- round of one execution - a JSON answer asked again - starts after the
    -- earlier round was finished, and gets its own entry)
    if e.execution_id == ARGV[2] and e.status == 'running' then existing = e.attempt end
    if e.status == 'running' and e.execution_id ~= ARGV[2] then
        e.status = 'interrupted'
        e.finished_at = ARGV[3]
        e.error = ARGV[4]
        redis.call('LSET', KEYS[1], i - 1, cjson.encode(e))
    end
end
-- the entry first, the counter set from it: a start repeated after a failure
-- part way finds its entry - no second entry, no skipped number (C4)
local attempt = existing
if not attempt then
    attempt = (tonumber(redis.call('HGET', KEYS[2], 'attempts')) or 0) + 1
    local entry = cjson.decode(ARGV[1])
    entry.attempt = attempt
    redis.call('RPUSH', KEYS[1], cjson.encode(entry))
end
if (tonumber(redis.call('HGET', KEYS[2], 'attempts')) or 0) < attempt then
    redis.call('HSET', KEYS[2], 'attempts', attempt)
end
return attempt
"""

# KEYS: the attempts list. ARGV: execution id ("" - the last entry), the fields
# to set (JSON), the statuses it may have (comma). The newest entry of that
# execution (an `extract` retry makes several under one id) - 1 if updated.
_UPDATE_ATTEMPT = RUN_CLOSED + """
if run_closed(KEYS[2]) then return 0 end
local n = redis.call('LLEN', KEYS[1])
for i = n - 1, 0, -1 do
    local e = cjson.decode(redis.call('LINDEX', KEYS[1], i))
    if ARGV[1] == '' or e.execution_id == ARGV[1] then
        local allowed = false
        for s in string.gmatch(ARGV[3], '[^,]+') do if s == e.status then allowed = true end end
        if not allowed then return 0 end
        for k, v in pairs(cjson.decode(ARGV[2])) do e[k] = v end
        redis.call('LSET', KEYS[1], i, cjson.encode(e))
        return 1
    end
end
return 0
"""


def attempts_key(task_id: str, workflow_id: str) -> str:
    # Own namespace on the task's shard: not under task:status:*, which code
    # scans expecting task hashes
    return f"{{shard:{default_sharding.get_shard(workflow_id)}}}:task:attempts:{task_id}"


@_best_effort
async def start_attempt(redis, workflow_id: str, task_id: str,
                        worker_id: str, execution_id: str, input_fingerprint: Optional[str] = None) -> int:
    """Record the start of an attempt. Returns the attempt number.

    Another attempt still "running" was interrupted - its worker stopped or
    restarted, and the task is taken up again: it is closed as `interrupted`
    (it stayed "running" in the record for good). Should it still finish, it
    records its real outcome over that (finish_attempt)."""
    CURRENT_EXECUTION.set(execution_id)
    entry = {
        "execution_id": execution_id,
        "worker_id": worker_id,
        "started_at": datetime.utcnow().isoformat(),
        "status": "running",
    }
    if input_fingerprint:
        # what the handler is given, hashed when the attempt starts (core/fingerprint.py) -
        # the evidence seal compares it with the input reconstructed from the records
        entry["input_fingerprint"] = input_fingerprint
    return await redis.eval(
        _START_ATTEMPT, 3,
        attempts_key(task_id, workflow_id).encode(), default_sharding.get_task_key(task_id, workflow_id).encode(),
        default_sharding.get_workflow_key("state", workflow_id).encode(),
        json.dumps(entry), execution_id, datetime.utcnow().isoformat(),
        "interrupted - the task was taken up again (its worker stopped or restarted)")


async def _update(redis, workflow_id: str, task_id: str, execution_id: Optional[str],
                  fields: Dict[str, Any], statuses: str) -> bool:
    execution_id = execution_id if execution_id is not None else (CURRENT_EXECUTION.get() or "")
    return bool(await redis.eval(_UPDATE_ATTEMPT, 2, attempts_key(task_id, workflow_id).encode(),
                                 default_sharding.get_workflow_key("state", workflow_id).encode(),
                                 execution_id, json.dumps(fields), statuses))


@_best_effort
async def note_attempt(redis, workflow_id: str, task_id: str, execution_id: Optional[str] = None,
                       **fields) -> None:
    """Add fields to the running attempt's record (the input fingerprint once
    the files the task reads are known). `execution_id`: default the attempt
    this message runs (CURRENT_EXECUTION) - also one closed as interrupted
    meanwhile: it still runs."""
    await _update(redis, workflow_id, task_id, execution_id, fields, "running,interrupted")


@_best_effort
async def finish_attempt(redis, workflow_id: str, task_id: str, status: str,
                         error: Optional[str] = None, answer: Optional[str] = None,
                         execution_id: Optional[str] = None) -> None:
    """Record how an attempt ended (completed, failed, scheduled, waiting,
    invalid_json, lost) - the attempt this message runs, or `execution_id`.
    `answer`: the raw answer, when it is why the attempt did not count (no
    valid JSON in it). One already finished stays (a redelivered message); one
    closed as interrupted that still finished records how."""
    fields: Dict[str, Any] = {"status": status, "finished_at": datetime.utcnow().isoformat()}
    if error:
        fields["error"] = error[:4000]
    if answer is not None:
        fields["answer"] = answer
    await _update(redis, workflow_id, task_id, execution_id, fields, "running,interrupted")


@_best_effort
async def discard_attempt(redis, workflow_id: str, task_id: str, why: str,
                          execution_id: Optional[str] = None) -> None:
    """An attempt that completed, but whose result did not count: the task had
    completed by another attempt, or was cancelled, first (its outcome stands)."""
    await _update(redis, workflow_id, task_id, execution_id, {"status": "discarded", "error": why[:4000]},
                  "completed")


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
