"""
Small read helpers for workflow state shared by the workers.
"""

import json
from typing import Any, Dict, Optional

from .sharding import default_sharding

# A workflow in one of these states is finished: nothing more may run for it.
TERMINAL_WORKFLOW_STATUSES = frozenset({"completed", "completed_with_skips", "failed", "cancelled"})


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
    """The task as stored by the workflow loader (includes its `retry` settings)."""
    workflow = await get_workflow_definition(redis, workflow_id)
    for task in (workflow or {}).get("tasks", []):
        if task.get("id") == task_id:
            return task
    return None
