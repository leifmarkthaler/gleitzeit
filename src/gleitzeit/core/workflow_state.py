"""
Small read helpers for workflow state shared by the workers.
"""

import json
import uuid
from typing import Any, Dict, Optional

from .sharding import default_sharding

# A workflow in one of these states is finished: nothing more may run for it.
from .statuses import WORKFLOW_FINAL as TERMINAL_WORKFLOW_STATUSES  # noqa: E402 (the one list)


async def get_workflow_status(redis, workflow_id: str) -> str:
    """Current status from the consolidated workflow state ('' if unknown)."""
    raw = await redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"status")
    if raw is None:
        return ""
    return raw.decode() if isinstance(raw, bytes) else raw


async def is_workflow_finished(redis, workflow_id: str) -> bool:
    return await get_workflow_status(redis, workflow_id) in TERMINAL_WORKFLOW_STATUSES


async def get_workflow_definition(redis, workflow_id: str) -> Optional[Dict[str, Any]]:
    """The workflow as stored by the loader: {workflow:data:<id>}.workflow, tasks at ["tasks"]."""
    raw = await redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(), b"workflow")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


async def get_task_definition(redis, workflow_id: str, task_id: str) -> Optional[Dict[str, Any]]:
    """The task as stored by the workflow loader (includes its `retry` settings).
    Through the run's graph (core/run_graph.py), like every task read."""
    from . import run_graph
    return await run_graph.task(redis, workflow_id, task_id)


class ResumeError(ValueError):
    """A failed workflow / task cannot be retried; the message says why."""


class SnapshotError(Exception):
    """A sealed run cannot be reopened: its snapshot could not be stored."""


async def _snapshot_before_reopening(redis, workflow_id: str) -> None:
    from .archive import build_manifest, get_archive
    version = await redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"evidence_version")
    if not version:
        return                                   # never sealed: nothing to keep
    archive = get_archive()
    if archive is None:
        return                                   # no archive: the earlier seal will say "no snapshot"
    try:
        await archive.put_snapshot(workflow_id, int(version), await build_manifest(redis, workflow_id, events=False))
    except Exception as e:
        raise SnapshotError(f"The run is sealed and its snapshot could not be stored ({e}) - not reopened") from e


async def request_resume(redis, workflow_id: str, task_ids=None) -> list:
    """Ask the DependencyWorker to resume a failed workflow.

    task_ids: the failed tasks to run again (default: all failed tasks).
    Returns the task ids that will be retried. Raises LookupError for an unknown
    workflow and ResumeError when there is nothing that can be retried.
    """
    from datetime import datetime

    status = await get_workflow_status(redis, workflow_id)
    if not status:
        raise LookupError(f"Workflow {workflow_id} not found")
    if status != "failed":
        raise ResumeError(f"Only failed workflows can be retried (this one is {status})")

    raw = await redis.smembers(default_sharding.get_workflow_key("tasks:failed", workflow_id).encode())
    failed = {m.decode() if isinstance(m, bytes) else m for m in raw}
    if task_ids:
        not_failed = set(task_ids) - failed
        if not_failed:
            raise ResumeError(f"Task(s) {', '.join(sorted(not_failed))} did not fail")
        retry = set(task_ids)
    else:
        retry = failed
    if not retry:
        raise ResumeError("The workflow has no failed tasks to retry")

    # its sealed evidence first: once reopened, the records change - the
    # earlier seal stays checkable only against a snapshot (docs/design/evidence.md)
    await _snapshot_before_reopening(redis, workflow_id)

    # Claimed and announced in one step (independent review, criterion R4): not
    # while an archiver holds the run or has committed it (a separate check of
    # the lock was check-then-act), and with a new finish generation - an
    # archiver that checked the old one cannot commit; `resume_requested` keeps
    # it from committing until the DependencyWorker has resumed the run
    from .archive_protocol import lock_key
    request = uuid.uuid4().hex
    outcome = await redis.eval(
        _REQUEST_RESUME, 3, default_sharding.get_workflow_key("state", workflow_id), lock_key(workflow_id),
        default_sharding.get_stream_key("workflow:resume", workflow_id),
        request, json.dumps(sorted(task_ids or [])), datetime.utcnow().isoformat(), workflow_id)
    outcome = outcome.decode() if isinstance(outcome, bytes) else outcome
    if outcome != "ok":
        raise ResumeError({
            "gone": "The run is no longer in Redis (archived) - replay it instead",
            "archived": "The run is archived - replay it instead",
            "archiving": "The run is being archived right now - retry it in a moment (from the archive "
                         "it can be replayed)",
            "pending": "A resume of this run is already on its way",
        }.get(outcome, f"Only failed workflows can be retried (this one is {outcome.removeprefix('status:')})"))
    return sorted(retry)


# KEYS: the run's state, its archive lock, the resume stream (one hash slot).
# ARGV: request id, task ids (JSON), now, run id. "ok", or why not - nothing written then.
_REQUEST_RESUME = """
if redis.call('TYPE', KEYS[1])['ok'] ~= 'hash' then return 'gone' end
if redis.call('HEXISTS', KEYS[1], 'archived_fence') == 1 then return 'archived' end
if redis.call('EXISTS', KEYS[2]) == 1 then return 'archiving' end
local status = redis.call('HGET', KEYS[1], 'status')
if status ~= 'failed' then return 'status:' .. tostring(status) end
local pending = redis.call('HGET', KEYS[1], 'resume_requested')
if pending then
  -- on its way only if its message is in the stream: a request whose script
  -- failed after marking it and before adding the message (Lua does not roll
  -- back) would otherwise refuse every resume and hold archiving off for good
  local recent = redis.call('XREVRANGE', KEYS[3], '+', '-', 'COUNT', 5000)
  for _, entry in ipairs(recent) do
    local f = entry[2]
    for i = 1, #f, 2 do if f[i] == 'request' and f[i + 1] == pending then return 'pending' end end
  end
end
-- the new finish generation first: from here on no archiver that checked the
-- old one commits, whatever else of this script happens
redis.call('HINCRBY', KEYS[1], 'finish_generation', 1)
redis.call('HSET', KEYS[1], 'resume_requested', ARGV[1])
redis.call('XADD', KEYS[3], '*', 'workflow_id', ARGV[4], 'task_ids', ARGV[2], 'timestamp', ARGV[3],
           'request', ARGV[1])
return 'ok'
"""

# The DependencyWorker took the request up (or found nothing to resume): the run
# may be archived again once it has finished. KEYS: state. ARGV: request id.
CLEAR_RESUME_REQUEST = """
if redis.call('HGET', KEYS[1], 'resume_requested') == ARGV[1] then
  return redis.call('HDEL', KEYS[1], 'resume_requested')
end
return 0
"""
