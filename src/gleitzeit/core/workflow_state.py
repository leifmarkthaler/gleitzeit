"""
Small read helpers for workflow state shared by the workers.
"""

import json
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
    # not while an archiver is at it: it checked the run as it is now and deletes
    # it from Redis afterwards (adversarial audit V04)
    if await redis.exists(f"{{shard:{default_sharding.get_shard(workflow_id)}}}:archive:lock:{workflow_id}".encode()):
        raise ResumeError("The run is being archived right now - retry it in a moment (from the archive "
                          "it can be replayed)")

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

    await redis.xadd(
        default_sharding.get_stream_key("workflow:resume", workflow_id).encode(),
        {
            b"workflow_id": workflow_id.encode(),
            b"task_ids": json.dumps(sorted(task_ids or [])).encode(),
            b"timestamp": datetime.utcnow().isoformat().encode(),
        },
    )
    return sorted(retry)
