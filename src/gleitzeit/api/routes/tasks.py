"""Task management endpoints"""

import time
import json
import uuid
import logging
from datetime import datetime
from typing import Dict, Optional, Tuple, List

from fastapi import APIRouter, Depends, HTTPException, Query
import redis.asyncio as aioredis

from ...core.sharding import default_sharding
from ...core import run_guard
from ...core.statuses import TASK_FINAL
from ...core import run_graph
from ...core import replay
from ...core.archive import ManifestRedis, archived_run, archived_task, get_archive
from ...core.run_index import list_tasks
from ...core.blobs import BlobMissing, materialize
from ...core.task_record import get_attempts, get_input
from ...core.workflow_state import (TERMINAL_WORKFLOW_STATUSES, ResumeError, SnapshotError, get_workflow_definition,
                                    get_workflow_status, request_resume)
from ..dependencies import get_redis

router = APIRouter()
logger = logging.getLogger(__name__)


async def _find_task_state(redis: aioredis.Redis, task_id: str) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    """Locate and decode the Redis hash that stores task state."""

    # First try to find the workflow ID for this task using the index
    workflow_id_bytes = await redis.hget(run_graph.TASK_WORKFLOW_INDEX, task_id.encode())

    if workflow_id_bytes:
        # Found the workflow, now get its shard
        workflow_id = workflow_id_bytes.decode()
        shard_bytes = await redis.hget(b"{shard:0}:index:workflow_shards", workflow_id.encode())

        if shard_bytes:
            # Direct lookup using the shard - no scanning!
            shard = shard_bytes.decode()
            key = f"{{shard:{shard}}}:task:status:{task_id}"
            state_data = await redis.hgetall(key.encode())

            if state_data:
                decoded = {k.decode(): v.decode() for k, v in state_data.items()}

                # Parse JSON encoded fields when possible
                for field in ("result", "error"):
                    if field in decoded:
                        try:
                            decoded[field] = json.loads(decoded[field])
                        except json.JSONDecodeError:
                            pass

                return key, decoded

            # A task of the run that has not been dispatched yet has no state hash
            # - it exists, it waits: "pending" (it was "Task not found", 404 -
            # client.wait_for_task failed on a busy server where the first task
            # had not started a second after submitting)
            graph = await run_graph.load(redis, workflow_id)
            if graph and graph.task(task_id):
                return key, {"status": "pending", "workflow_id": workflow_id}

    # Not in Redis (any more): the archive. (This used to SCAN the whole
    # keyspace - on every request for an unknown task id.)
    manifest, task = await archived_task(task_id)
    if task:
        return f"archive:{manifest['workflow_id']}", {
            **task["state"], "workflow_id": manifest["workflow_id"], "archived": True}
    return None, None


async def _reader(redis, workflow_id: str):
    """(reader, manifest): Redis for a live run; for an archived run a read-only
    view of its manifest with the same interface (core/archive.ManifestRedis)."""
    if await get_workflow_definition(redis, workflow_id):
        return redis, None
    manifest = await archived_run(workflow_id)
    return (ManifestRedis(manifest), manifest) if manifest else (redis, None)


def _decode_logs(entries):
    decoded = []
    for entry in entries:
        try:
            decoded.append(json.loads(entry.decode()))
        except json.JSONDecodeError:
            decoded.append({"message": entry.decode()})
    return decoded


async def _task_definition(reader, workflow_id: str, task_id: str) -> Optional[Dict]:
    """A task of a run (live or archived reader) by its id or its name."""
    graph = await run_graph.load(reader, workflow_id)
    if not graph:
        return None
    return graph.task(task_id) or next((t for t in graph.tasks if t.get("name") == task_id), None)


@router.get("/list")
async def list_task_ids(
    limit: int = 100,
    offset: int = 0,
    status: Optional[str] = None,
    workflow_id: Optional[str] = None,
    exclude_label: Optional[List[str]] = Query(None),
    agents: bool = False,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Tasks of the newest runs (or of one run), with their details - live and
    archived. `exclude_label` (repeatable): leave out runs with that label (the
    UI: the test suite's runs, "test"). `agents=true`: only the tasks that are
    agents (core/agents.py - the rules in gleitzeit.yaml `agents:`), each with
    `agent`: via, model, tokens. Reads only what the page needs (core/run_index.py)."""
    limit = max(1, min(limit, 1000))
    tasks, more = await list_tasks(redis, limit, max(0, offset), status, workflow_id, exclude_label, agents)
    return {
        "tasks": tasks,
        "task_ids": [t["task_id"] for t in tasks],
        "total": offset + len(tasks) + (1 if more else 0),
        "more": more,
        "limit": limit,
        "offset": offset,
    }


from pydantic import BaseModel, Field

class TasksRequest(BaseModel):
    """Request model for getting multiple tasks"""
    task_ids: List[str] = Field(..., description="List of task IDs to retrieve")

@router.post("/")
async def get_tasks(
    request: TasksRequest,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get data for multiple tasks by their IDs"""

    tasks = []
    for task_id in request.task_ids[:100]:  # Limit to 100 tasks at once
        # Find the task state key
        state_key, state = await _find_task_state(redis, task_id)

        if not state_key or not state:
            continue  # Skip missing tasks

        task_info = {
            "task_id": task_id,
            **state
        }
        tasks.append(task_info)

    return {
        "tasks": tasks,
        "requested": len(request.task_ids),
        "found": len(tasks)
    }


@router.get("/{task_id}/agent")
async def get_task_agent(task_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """One agent - as on the run's Agents tab (core/agents.py): how it was found,
    model, prompt / conversation, answer, tokens, tool calls, where, used by.
    404 if the task is unknown or is not an agent by the rules."""
    from ...core.agents import agents_of
    from ...core.archive import build_manifest
    from ...core.archive import get_archive
    _, state = await _find_task_state(redis, task_id)
    if not state or not state.get("workflow_id"):
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
    workflow_id = state["workflow_id"]
    if state.get("archived"):
        manifest, reader = await archived_run(workflow_id), None
    else:
        manifest, reader = await build_manifest(redis, workflow_id, events=False), redis
    if not manifest:
        raise HTTPException(status_code=404, detail=f"The run of task {task_id} is gone")
    view = await agents_of(manifest, reader=reader, archive=get_archive(), only=task_id)
    if not view["agents"]:
        raise HTTPException(status_code=404, detail=f"Task {task_id} is not an agent (gleitzeit.yaml agents: rules)")
    return {"workflow_id": workflow_id, "rules": view["rules"], **view["agents"][0]}


@router.get("/{task_id}/definition")
async def get_task_definition(task_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """The task as defined - its node in the run's graph: name, type / method,
    params as written (not resolved), dependencies, retry, timeout, join, and for
    a map or loop instance its scope. Live and archived tasks; 404 if unknown."""
    from ...core import run_graph
    _, state = await _find_task_state(redis, task_id)
    if not state or not state.get("workflow_id"):
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
    workflow_id = state["workflow_id"]
    reader, _ = await _reader(redis, workflow_id)
    node = await run_graph.task(reader, workflow_id, task_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"Task {task_id} has no definition in its run")
    return {"task_id": task_id, "workflow_id": workflow_id, "definition": node}


@router.get("/{task_id}")
async def get_task(
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get task status and details"""

    state_key, state = await _find_task_state(redis, task_id)
    if not state_key or not state:
        raise HTTPException(status_code=404, detail="Task not found")

    # Get workflow_id from state or from index if not in state
    workflow_id = state.get("workflow_id")
    if not workflow_id:
        # Check the task->workflow index
        workflow_id_bytes = await redis.hget(run_graph.TASK_WORKFLOW_INDEX, task_id.encode())
        if workflow_id_bytes:
            workflow_id = workflow_id_bytes.decode()

    return {
        "task_id": task_id,
        "workflow_id": workflow_id,
        "state": state,
    }


@router.get("/{task_id}/result")
async def get_task_result(task_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """The task's result as its real value (a large result is stored as a blob
    and appears as a reference in the task state; here it is read)."""
    state_key, state = await _find_task_state(redis, task_id)
    if not state_key or not state:
        raise HTTPException(status_code=404, detail="Task not found")
    if "result" not in state:
        return {"task_id": task_id, "status": state.get("status"), "result": None}
    # Already decoded by _find_task_state (live) / the manifest (archived). It was
    # decoded a second time here, turning a string result that looks like JSON
    # ('{"a": 1}', "42", "true") into a dict, number or bool.
    value = state["result"]
    try:
        value = await materialize(redis, value)
    except BlobMissing as e:
        raise HTTPException(status_code=410, detail=str(e))
    return {"task_id": task_id, "status": state.get("status"), "result": value}


@router.get("/{task_id}/logs")
async def get_task_logs(
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """The log entries of a task: its workflow's logs (all levels) that name it.

    (This used to SCAN the whole keyspace for a `task:logs:<id>` key that nothing
    writes - on every task page view - and always returned nothing.)"""
    from ...core.stateless_log_service import StatelessLogService
    _, state = await _find_task_state(redis, task_id)
    workflow_id = (state or {}).get("workflow_id")
    if not workflow_id:
        return {"task_id": task_id, "logs": []}
    logs = []
    for level in ("DEBUG", "INFO", "WARNING", "ERROR"):
        entries = await StatelessLogService.query_logs(redis=redis, level=level,
                                                       workflow_id=workflow_id, limit=1000)
        logs += [e for e in entries if e.get("task_id") == task_id]
    logs.sort(key=lambda e: e.get("timestamp", ""))
    return {"task_id": task_id, "log_count": len(logs), "logs": logs}


@router.get("/{task_id}/events")
async def get_task_events(
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get task execution events for timeline view"""

    # First, get the workflow_id for this task
    state_key, state = await _find_task_state(redis, task_id)
    if not state_key or not state:
        return {"task_id": task_id, "events": []}

    workflow_id = state.get("workflow_id")
    if not workflow_id:
        # If no workflow_id, create synthetic events from task state
        events = []

        # Add creation event if we have created_at
        if state.get("created_at"):
            events.append({
                "event_type": "task_created",
                "timestamp": state.get("created_at"),
                "data": {"task_id": task_id, "status": "created"}
            })

        # Add execution start event
        if state.get("executed_at"):
            events.append({
                "event_type": "task_started",
                "timestamp": state.get("executed_at"),
                "data": {"task_id": task_id, "status": "running"}
            })

        # Add completion or failure event
        if state.get("completed_at"):
            event_type = "task_completed" if state.get("status") == "completed" else f"task_{state.get('status', 'finished')}"
            event_data = {"task_id": task_id, "status": state.get("status", "unknown")}

            if state.get("result"):
                event_data["result"] = state.get("result")
            if state.get("error"):
                event_data["error"] = state.get("error")

            events.append({
                "event_type": event_type,
                "timestamp": state.get("completed_at"),
                "data": event_data
            })

        return {"task_id": task_id, "events": events}

    # Look for events in the event stream
    events = []

    # The run's event stream (it called a get_shard_id() that does not exist, so
    # this always fell back to SCANning the keyspace)
    stream_key = f"{{shard:{default_sharding.get_shard(workflow_id)}}}:events:{workflow_id}".encode()
    event_stream_key = stream_key if await redis.exists(stream_key) else None

    if not event_stream_key:
        manifest = await archived_run(workflow_id)       # archived: events from the manifest
        if manifest:
            for entry in manifest.get("events", []):
                if entry.get("task_id") != task_id:
                    continue
                try:
                    data = json.loads(entry.get("data") or "{}")
                except ValueError:
                    data = {}
                events.append({**entry, "data": data, "event_id": entry.get("id")})
            return {"task_id": task_id, "workflow_id": workflow_id, "archived": True,
                    "event_count": len(events), "events": events}

    if event_stream_key:
        try:
            # Read events from the stream with timeout
            import asyncio
            stream_events = await asyncio.wait_for(
                redis.xrange(event_stream_key, min=b"-", max=b"+"),
                timeout=3.0
            )
        except asyncio.TimeoutError:
            logger.warning(f"Timeout reading events from stream {event_stream_key}")
            stream_events = []
        except Exception as e:
            logger.error(f"Error reading events from stream: {e}")
            stream_events = []

        for event_id, event_data in stream_events:
            # Decode event data
            decoded_event = {}
            for key, value in event_data.items():
                key_str = key.decode() if isinstance(key, bytes) else key
                value_str = value.decode() if isinstance(value, bytes) else value

                # Parse JSON fields
                if key_str == "data":
                    try:
                        decoded_event[key_str] = json.loads(value_str)
                    except json.JSONDecodeError:
                        decoded_event[key_str] = value_str
                else:
                    decoded_event[key_str] = value_str

            # Only include events for this task
            if decoded_event.get("task_id") == task_id:
                events.append({
                    "event_id": event_id.decode() if isinstance(event_id, bytes) else event_id,
                    "event_type": decoded_event.get("event_type", "unknown"),
                    "timestamp": decoded_event.get("timestamp", ""),
                    "data": decoded_event.get("data", {}),
                    "level": decoded_event.get("level", "info")
                })

    # If no events found in stream, create synthetic events from task state
    if not events:
        # Add basic state-based events
        if state.get("created_at"):
            events.append({
                "event_type": "task_created",
                "timestamp": state.get("created_at"),
                "data": {"task_id": task_id, "status": "created"}
            })

        if state.get("executed_at"):
            events.append({
                "event_type": "task_started",
                "timestamp": state.get("executed_at"),
                "data": {"task_id": task_id, "status": "running", "worker": state.get("worker_id")}
            })

        if state.get("completed_at"):
            event_type = "task_completed" if state.get("status") == "completed" else f"task_{state.get('status', 'finished')}"
            event_data = {"task_id": task_id, "status": state.get("status", "unknown")}

            if state.get("result"):
                event_data["result"] = state.get("result")
            if state.get("error"):
                event_data["error"] = state.get("error")

            events.append({
                "event_type": event_type,
                "timestamp": state.get("completed_at"),
                "data": event_data
            })

    return {
        "task_id": task_id,
        "workflow_id": workflow_id,
        "event_count": len(events),
        "events": events
    }


@router.post("/{task_id}/retry")
async def retry_task(
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Run a failed task again: resumes its (failed) workflow.

    Tasks that were blocked because of it run as well once it succeeds.
    """
    task_state_key, state = await _find_task_state(redis, task_id)
    if not task_state_key or not state:
        raise HTTPException(status_code=404, detail="Task not found")
    workflow_id = state.get("workflow_id")
    if not workflow_id:
        raise HTTPException(status_code=400, detail="Workflow ID missing for task")
    status = state.get("status") or "not started"
    if status != "failed":
        raise HTTPException(status_code=400,
                            detail=f"Only failed tasks can be retried (this one is {status})")
    try:
        retried = await request_resume(redis, workflow_id, [task_id])
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except SnapshotError as e:                 # a sealed run whose evidence could not be kept
        raise HTTPException(status_code=409, detail=str(e))
    except ResumeError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "task_id": task_id,
        "workflow_id": workflow_id,
        "status": "retrying",
        "retried_tasks": retried,
        "message": "Task submitted for retry; the workflow is resumed",
    }


class TaskReplayRequest(BaseModel):
    """Run one task again on its own, with the input it received."""
    params: Optional[Dict] = Field(None, description="Parameters to change (merged over the recorded input)")


@router.post("/{task_id}/replay")
async def replay_task(task_id: str, request: TaskReplayRequest = TaskReplayRequest(),
                      redis: aioredis.Redis = Depends(get_redis)):
    """Run a single task again in isolation - a new one-task run linked to the
    original - with exactly the input it received (reconstructed from the
    upstream results; optionally changed). The original run is not touched."""
    from .workflows import _link_replay, _enqueue, labels_of
    task_state_key, state = await _find_task_state(redis, task_id)
    if not task_state_key or not state:
        raise HTTPException(status_code=404, detail="Task not found")
    workflow_id = state.get("workflow_id")
    reader, manifest = await _reader(redis, workflow_id)
    definition = await _task_definition(reader, workflow_id, task_id)
    if not definition:
        raise HTTPException(status_code=404, detail="Task definition not found")
    recorded, missing = await get_input(reader, workflow_id, task_id)
    if recorded is None:
        raise HTTPException(status_code=404, detail="Task definition not found")
    if missing:
        raise HTTPException(status_code=409, detail="The input can't be reconstructed: no result of "
                            + ", ".join(missing))

    key = definition.get("key", task_id)
    new_id = f"workflow-{uuid.uuid4()}"
    workflow = {"name": f"replay of {key}", "tasks": [{
        "name": key,
        "protocol": definition["protocol"],
        "method": definition["method"],
        "params": {**recorded, **(request.params or {})},
        "timeout": definition.get("timeout", 300),
        "retry": {"max_attempts": 1},       # debugging: show the first failure as it is
    }]}
    plan = {b"replay_of": workflow_id.encode(), b"replay_of_task": task_id.encode(),
            b"definition_changed": b"1" if request.params else b"0", b"reuse": b"{}"}

    async def write_plan():                 # after the claim (core/run_guard.py)
        await run_guard.write(redis, new_id, [run_guard.hset(replay.plan_key(new_id), plan)], strict=True)
    await _enqueue(redis, workflow, new_id, {"replay_of": workflow_id, "replay_of_task": task_id},
                   await labels_of(redis, workflow_id), setup=write_plan)
    await _link_replay(redis, workflow_id, new_id, manifest is not None)
    return {"workflow_id": new_id, "replay_of": workflow_id, "replay_of_task": task_id, "status": "submitted"}


@router.get("/{task_id}/attempts")
async def task_attempts(task_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """Every attempt of a task (start/end, worker, status, error) and the input of
    the latest one."""
    task_state_key, state = await _find_task_state(redis, task_id)
    if not task_state_key or not state:
        raise HTTPException(status_code=404, detail="Task not found")
    workflow_id = state.get("workflow_id")
    reader, manifest = await _reader(redis, workflow_id)
    recorded, missing = await get_input(reader, workflow_id, task_id)
    definition = await _task_definition(reader, workflow_id, task_id) or {}
    workflow_status = await reader.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"status")
    if manifest:
        attempts = next((t["attempts"] for t in manifest["tasks"] if t["task_id"] == task_id), [])
    else:
        attempts = await get_attempts(redis, workflow_id, task_id)
    return {"task_id": task_id, "workflow_id": workflow_id, "key": definition.get("key", task_id),
            "workflow_status": workflow_status.decode() if workflow_status else None,
            "archived": bool(manifest),
            "attempts": attempts,
            "input": recorded, "input_missing": missing,
            "reused_from": state.get("reused_from")}


@router.post("/{task_id}/cancel")
async def cancel_task(
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Cancel a task - the task only; the run continues.

    A running task is stopped by its worker (within a second). The
    DependencyWorker decides what follows: dependents by their join rules
    (cancelled too by default - docs/patterns/join_rules.md), and the run ends
    `cancelled` once the rest has finished, unless the cancel was absorbed.
    (Until 0.0.11 a cancelled task cancelled its whole run; to stop everything
    use POST /workflows/{id}/cancel.)
    """
    _, state = await _find_task_state(redis, task_id)
    if state and state.get("archived"):
        raise HTTPException(status_code=409, detail="The task's workflow is finished (archived)")
    workflow_id = (state or {}).get("workflow_id")
    if not workflow_id:
        # not dispatched yet: no state, but the loader indexed it
        raw = await redis.hget(run_graph.TASK_WORKFLOW_INDEX, task_id.encode())
        workflow_id = raw.decode() if raw else None
    if not workflow_id:
        raise HTTPException(status_code=404, detail="Task not found")

    status = (state or {}).get("status") or "pending"
    if status in TASK_FINAL:
        raise HTTPException(status_code=409, detail=f"Task cannot be cancelled in status: {status}")
    workflow_status = await get_workflow_status(redis, workflow_id)
    if workflow_status in TERMINAL_WORKFLOW_STATUSES:
        raise HTTPException(status_code=409, detail=f"Workflow already finished: {workflow_status}")

    # the status first: workers stop it / never start it; then the
    # DependencyWorker (task:cancelled) records it and decides what follows
    if await run_guard.write(redis, workflow_id, [run_guard.hset(default_sharding.get_task_key(task_id, workflow_id), {
            b"status": b"cancelled",
            b"cancelled_at": datetime.utcnow().isoformat().encode(),
            b"cancelled_reason": b"user_requested",
            b"workflow_id": workflow_id.encode()})]):
        raise HTTPException(status_code=409, detail="The run is no longer in Redis (archived) - nothing to cancel")
    await redis.xadd(
        default_sharding.get_stream_key("task:cancelled", workflow_id).encode(),
        {b"task_id": task_id.encode(), b"workflow_id": workflow_id.encode(),
         b"reason": b"user_requested", b"timestamp": datetime.utcnow().isoformat().encode()})
    return {
        "task_id": task_id,
        "status": "cancelled",
        "workflow_id": workflow_id,
        "workflow_status": workflow_status,
        "message": "Task cancelled - its dependents follow their join rules (cancelled by default); "
                   "the run continues",
    }

