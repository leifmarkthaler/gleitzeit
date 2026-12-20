"""
Workflow submission and management endpoints
"""

import time
import json
import logging
import uuid
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple, Union

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query, Response
from pydantic import BaseModel, Field

from ...core.sharding import default_sharding
from ...core import handler_defaults
from ...core import replay
from ...core import required_reuse
from ...core.archive import archived_run, delete_run, get_archive, mark_finished
from ...core.run_index import archived_index_key, list_runs, live_index_key
from ...core.statuses import TASK_FINAL
from ...core import run_graph
from ...core.event_store import EventLevel, EventStore
from ...core.events import EventType
from ...core.workflow_state import (TERMINAL_WORKFLOW_STATUSES, ResumeError, SnapshotError, get_workflow_definition, get_workflow_status,
                                   request_resume)
from ..dependencies import get_redis

logger = logging.getLogger(__name__)
router = APIRouter()


class WorkflowSubmitRequest(BaseModel):
    """Workflow submission request"""
    workflow: Dict[str, Any] = Field(..., description="Workflow definition")
    workflow_id: Optional[str] = Field(None, description="Optional workflow ID")
    metadata: Optional[Dict[str, Any]] = Field(default_factory=dict, description="Optional metadata")
    labels: Optional[List[str]] = Field(None, description="Labels kept with the run, e.g. [\"test\"] - "
                                                          "lists can hide or show runs by them")


class WorkflowSubmitResponse(BaseModel):
    """Workflow submission response"""
    workflow_id: str
    status: str
    message: str
    submitted_at: str


@router.get("/list")
async def list_workflows(
    limit: int = 100,
    offset: int = 0,
    status: Optional[str] = None,
    exclude_label: Optional[List[str]] = Query(None),
    redis: aioredis.Redis = Depends(get_redis)
):
    """Runs, newest first - live ones and archived ones (`"archived": true`).
    `exclude_label` (repeatable): runs with that label left out before paging
    (the UI: the test suite's runs, "test"). Reads only the requested page
    (core/run_index.py)."""
    limit = max(1, min(limit, 1000))
    workflows, total = await list_runs(redis, limit, max(0, offset), status, exclude_label)
    return {
        "workflows": workflows,
        "workflow_ids": [w["workflow_id"] for w in workflows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


from pydantic import BaseModel, Field

class WorkflowsRequest(BaseModel):
    """Request model for getting multiple workflows"""
    workflow_ids: List[str] = Field(..., description="List of workflow IDs to retrieve")

@router.post("/")
async def get_workflows(
    request: WorkflowsRequest,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get data for multiple workflows by their IDs"""

    workflows = []
    for workflow_id in request.workflow_ids[:100]:  # Limit to 100 workflows at once
        # Get consolidated workflow state
        state_key = default_sharding.get_workflow_key("state", workflow_id)
        state_data = await redis.hgetall(state_key.encode())

        if not state_data:
            continue  # Skip missing workflows

        # Get workflow data
        data_key = default_sharding.get_workflow_key("data", workflow_id)
        workflow_data = await redis.hget(data_key.encode(), b"workflow")

        workflow_info = {
            "workflow_id": workflow_id,
            "status": {k.decode(): v.decode() for k, v in state_data.items()}
        }

        if workflow_data:
            data = json.loads(workflow_data)
            workflow_info["name"] = data.get("name", "Unnamed")
            workflow_info["description"] = data.get("description", "")
            workflow_info["task_count"] = len(data.get("tasks", []))
            workflow_info["version"] = data.get("version", "")

        workflows.append(workflow_info)

    return {
        "workflows": workflows,
        "requested": len(request.workflow_ids),
        "found": len(workflows)
    }


class WorkflowValidateRequest(BaseModel):
    """Workflow validation request"""
    workflow: Dict[str, Any] = Field(..., description="Workflow definition to validate")


async def _check_workflow(raw_workflow: Dict[str, Any]):
    """Run the loader's transform + validation (what the WorkflowLoader will do).

    Returns (transformed workflow or None, list of errors, list of warnings).
    """
    import copy
    from ...workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    from ...workers.base import WorkerConfig

    worker = WorkflowLoaderWorkerV2(WorkerConfig(
        worker_type="workflow_loader", worker_id="validation_worker", consumer_group="validation",
        redis_url="redis://localhost:6379",  # not used: transform/validate need no Redis
        batch_size=1,
    ))
    try:
        transformed = await worker.transform_workflow(copy.deepcopy(raw_workflow),
                                                      f"validation_{uuid.uuid4().hex[:12]}")
    except Exception as e:
        return None, [str(e)], []
    errors = worker.validate_workflow(transformed)
    return transformed, errors, worker.last_warnings


@router.post("/validate")
async def validate_workflow(
    request: WorkflowValidateRequest
):
    """
    Validate a workflow definition without submitting it.
    Uses the actual WorkflowLoaderWorkerV2 transform and validation logic.
    """
    transformed, errors, warnings = await _check_workflow(request.workflow)
    if errors:
        return {"valid": False, "errors": errors, "warnings": warnings}

    tasks = transformed.get('tasks', [])
    return {
        "valid": True,
        "message": "Workflow validation passed",
        "warnings": warnings,
        "summary": {
            'name': transformed.get('name', 'Unnamed'),
            'task_count': len(tasks),
            'has_dependencies': any(task.get('dependencies') for task in tasks),
        },
    }


class DuplicateWorkflowId(Exception):
    """A run with this workflow id exists already (live or archived)."""


LABEL = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")


def _labels(labels: Optional[List[str]]) -> List[str]:
    """Checked labels: at most 10, each 1-40 letters, digits, `_ . -`."""
    labels = list(dict.fromkeys(labels or []))
    bad = [l for l in labels if not isinstance(l, str) or not LABEL.match(l)]
    if bad or len(labels) > 10:
        raise HTTPException(status_code=400, detail="labels: at most 10, each 1-40 letters, digits, "
                                                    f"'_', '.', '-' (not: {', '.join(map(str, bad)) or 'more than 10'})")
    return labels


async def labels_of(redis, workflow_id: str) -> List[str]:
    """A run's labels - live, or from its archived manifest (a replay inherits them)."""
    raw = await redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"labels")
    if raw is None:
        manifest = await archived_run(workflow_id)
        raw = ((manifest or {}).get("state") or {}).get("labels")
    try:
        labels = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [l for l in labels if isinstance(l, str)] if isinstance(labels, list) else []


async def _enqueue(redis, workflow: Dict[str, Any], workflow_id: str,
                   metadata: Optional[Dict[str, Any]] = None, labels: Optional[List[str]] = None) -> str:
    """Hand a workflow to the WorkflowLoader. Returns the stream it went to.

    Raises DuplicateWorkflowId if the id is taken: a second submission with the
    same id used to be merged into the existing run (mixed tasks, wrong counts).
    """
    now = datetime.utcnow().isoformat().encode()
    state_key = default_sharding.get_workflow_key("state", workflow_id).encode()
    shard = default_sharding.get_shard(workflow_id)
    if await redis.zscore(archived_index_key(shard), workflow_id.encode()) is not None \
            or not await redis.hsetnx(state_key, b"workflow_id", workflow_id.encode()):
        raise DuplicateWorkflowId(workflow_id)
    stream_key = default_sharding.get_stream_key("workflow:load", workflow_id=workflow_id)
    # One transaction (all keys are on the workflow's shard): the state never
    # says "submitted" without the stream entry the loader needs (a crash in
    # between left runs "submitted" forever), and is written before the loader
    # can set a newer status. The run is in the run index (the lists) from now
    # on - not only once loaded: a run the loader has not taken (busy, stuck,
    # down) was in no list
    name = workflow.get("name") if isinstance(workflow, dict) else None
    async with redis.pipeline(transaction=True) as tx:
        tx.hset(state_key, mapping={b"workflow_id": workflow_id.encode(), b"status": b"submitted",
                                    b"submitted_at": now,
                                    **({b"name": str(name)[:255].encode()} if name else {}),
                                    **({b"labels": json.dumps(labels).encode()} if labels else {})})
        tx.zadd(live_index_key(shard), {workflow_id.encode(): time.time()}, nx=True)
        tx.xadd(stream_key.encode(), {
            b"workflow_id": workflow_id.encode(),
            b"workflow": json.dumps(workflow).encode(),
            b"metadata": json.dumps(metadata or {}).encode(),
            b"submitted_at": now,
            b"source": b"api",
        })
        message_id = (await tx.execute())[-1]          # the stream entry's id (state, index, entry)
    await redis.hset(state_key, b"stream_message_id", message_id)
    return stream_key


@router.post("/submit", response_model=WorkflowSubmitResponse)
async def submit_workflow(
    request: WorkflowSubmitRequest,
    redis: aioredis.Redis = Depends(get_redis)
):
    """
    Submit a workflow for execution.

    The workflow is submitted to the workflow:load stream where it will be:
    1. Picked up by WorkflowLoaderWorker for validation
    2. If valid, forwarded to workflow:submitted stream
    3. Processed by DependencyWorker to create tasks
    4. Tasks executed by TaskExecutionWorker
    """
    workflow_id = request.workflow_id or str(uuid.uuid4())
    labels = _labels(request.labels)
    try:
        stream_key = await _enqueue(redis, request.workflow, workflow_id, request.metadata, labels)
    except DuplicateWorkflowId:
        raise HTTPException(status_code=409, detail=f"Workflow id {workflow_id} is already used "
                                                    "(choose another id, or omit it)")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to submit workflow: {str(e)}")
    return WorkflowSubmitResponse(
        workflow_id=workflow_id,
        status="submitted",
        message=f"Workflow submitted to stream {stream_key}",
        submitted_at=datetime.utcnow().isoformat()
    )


class ReplayRequest(BaseModel):
    """Replay a finished workflow as a new, linked run."""
    from_task: Optional[str] = Field(None, description="Task id to re-run from (with everything downstream); "
                                                      "default: everything, unless the definition changed")
    workflow: Optional[Dict[str, Any]] = Field(None, description="Corrected workflow definition; "
                                                                "default: the original one")
    version: Optional[Union[int, str]] = Field(None, description="Start from this version of the run's history: "
                                               "v0 (default) plus the tasks added up to it; 'head': all")
    reuse_items: bool = Field(False, description="Map / loop items of forced tasks (a plain replay, below "
                                                  "from_task) are checked by their recorded input instead of run")
    # Any here, checked by required_reuse.check_names: a list of distinct names exactly as given
    require_reuse: Optional[Any] = Field(None, description="Tasks, or instances of a map or loop body "
                                         "(choice_model#1, fetch[0]), that must take the original's result: each "
                                         "is reused, or refused before it can reach a handler - never run "
                                         "(docs/features/replay.md, 'Required reuse')")


async def _definition_at(redis, workflow_id: str, original: Dict[str, Any], manifest: Optional[Dict[str, Any]],
                         version) -> Tuple[Dict[str, Any], int, str]:
    """The original's definition (loaded form) at `version`: v0 plus the tasks
    added (cause "added") in versions 1..N - expansions are recomputed by the
    replay, not taken over (docs/decisions/replay.md, section 2). Returns
    (definition, version, its commit address). ValueError: no such version,
    or an added task depends on something the definition at N does not have
    (a map item, a task of a later version) - refused, never left out."""
    from ...core import commits
    if manifest:
        chain = (manifest.get("graph") or {}).get("commits") or []
        entries = (manifest.get("graph") or {}).get("added") or []
    else:
        chain = [a.decode() for a in await redis.lrange(commits.commits_key(workflow_id), 0, -1)]
        entries = await commits.added_entries(redis, workflow_id)
    head = len(chain) - 1
    n = head if version == "head" else version
    if not isinstance(n, int) or isinstance(n, bool) or n < 0 or n > max(head, 0):
        raise ValueError(f"No version {version!r} - the run has versions 0 to {max(head, 0)} (or 'head')")
    added = [e["task"] for e in entries if e.get("v", 0) <= n and (e["task"].get("origin") or "added") == "added"]
    definition = {**original, "tasks": list(original.get("tasks", [])) + added}
    ids = {t["id"]: t.get("key", t["id"]) for t in definition["tasks"]}
    dangling = sorted(f"{t.get('key')} (on {d})" for t in added for d in t.get("dependencies", []) if d not in ids)
    if dangling:
        raise ValueError("Added tasks depend on what version {} does not contain - a map or loop instance, or a "
                         "task of a later version: {}. Replay from an earlier version, or from 'head'"
                         .format(n, ", ".join(dangling)))
    return definition, n, chain[n] if chain else ""


@router.post("/{workflow_id}/replay")
async def replay_workflow(
    workflow_id: str,
    request: ReplayRequest,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Replay a finished workflow as a new run linked to it (the original is not
    changed). Tasks that need not run again reuse the original's results - see
    core/replay.py for the rules."""
    if request.require_reuse is not None:
        # an older server ignores the field here and replays as usual - so it is taken only where
        # an older server has no endpoint at all
        raise HTTPException(status_code=422, detail="require_reuse is accepted only at "
                                                    f"POST /workflows/{workflow_id}/replay/protected - "
                                                    "nothing was submitted")
    return await _replay(workflow_id, request, redis)


@router.post("/{workflow_id}/replay/protected")
async def replay_workflow_protected(
    workflow_id: str,
    request: ReplayRequest,
    redis: aioredis.Redis = Depends(get_redis)
):
    """A replay with required reuse (docs/features/replay.md, "Required reuse"): `require_reuse`
    is required here. An older server has no such endpoint - it creates nothing."""
    if request.require_reuse is None:
        raise HTTPException(status_code=422, detail="require_reuse is required at this endpoint "
                                                    "(an ordinary replay: POST .../replay)")
    return await _replay(workflow_id, request, redis)


async def _replay(workflow_id: str, request: "ReplayRequest", redis) -> Dict[str, Any]:
    original = await get_workflow_definition(redis, workflow_id)
    manifest = None if original else await archived_run(workflow_id)
    if manifest:
        original = manifest["definition"]
    if not original:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found")
    status = manifest["status"] if manifest else await get_workflow_status(redis, workflow_id)
    if status not in replay.FINISHED:
        raise HTTPException(status_code=400, detail=f"Only finished workflows can be replayed (this one is {status})")
    required = None
    if request.require_reuse is not None:
        try:
            required = required_reuse.check_names(request.require_reuse)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    from_version, version_commit = 0, ""
    if request.version not in (None, 0):
        try:
            original, from_version, version_commit = await _definition_at(redis, workflow_id, original, manifest,
                                                                          request.version)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    new_raw = request.workflow or replay.submittable(original)
    loaded, errors, _ = await _check_workflow(new_raw)
    if errors:
        raise HTTPException(status_code=400, detail={"message": "Invalid workflow", "errors": errors})

    completed, archived_results, archived_origins = set(), {}, {}
    if manifest:
        for t in manifest["tasks"]:
            if t["state"].get("status") == "completed":
                completed.add(t["key"])
                archived_results[t["key"]] = t["state"].get("result")
                if t["state"].get("reused_from"):                 # it was reused there too: who produced it
                    archived_origins[t["key"]] = t["state"]["reused_from"]
        # a map / loop with gaps runs again also once the run is archived - it
        # was reused whole, None for its failed items (audit 0.5.6, R3)
        from ...core.archive import ManifestRedis
        graph = await run_graph.load(ManifestRedis(manifest), workflow_id, cached=False)
        if graph:
            status_of = {t["task_id"]: t["state"].get("status") for t in manifest["tasks"]}
            completed -= replay.with_gaps(graph.tasks, status_of)
    else:
        for t in original.get("tasks", []):
            if await redis.hget(default_sharding.get_task_key(t["id"], workflow_id).encode(), b"status") == b"completed":
                completed.add(t.get("key", t["id"]))
        # a map / loop that completed with failed instances (a tolerant join)
        # is not reused as a whole: it runs again, its completed instances are
        # reused one by one - only the gaps run
        graph = await run_graph.load(redis, workflow_id)
        if graph:
            status_of = {}
            for t in graph.tasks:
                raw = await redis.hget(default_sharding.get_task_key(t["id"], workflow_id).encode(), b"status")
                status_of[t["id"]] = raw.decode() if raw else None
            completed -= replay.with_gaps(graph.tasks, status_of)
    # a task that would run with other handler defaults now (gleitzeit.yaml:
    # default_model, default_options, the Python mode) is not reused - it runs
    # (audit 0.5.6, R4; core/handler_defaults.py)
    if manifest:
        recorded = {t["key"]: t["state"].get("handler_defaults") for t in manifest["tasks"]}
    else:
        recorded = {}
        for t in original.get("tasks", []):
            recorded[t.get("key", t["id"])] = await redis.hget(
                default_sharding.get_task_key(t["id"], workflow_id).encode(), handler_defaults.FIELD)
    for t in original.get("tasks", []):
        key = t.get("key", t["id"])
        then = recorded.get(key)
        if key in completed and then is not None:
            then = then if isinstance(then, bytes) else str(then).encode()
            if await handler_defaults.difference(redis, t.get("protocol"), t.get("params"), then):
                completed.discard(key)
    try:
        p = replay.plan(original, loaded, completed, request.from_task)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # decisions defined before the current contract run again only on the playback path - their
    # recorded answers reused, established here from the plan and the source run's records, before
    # anything is dispatched (core/decision_contract.historical_replay_problems)
    from ...core import decision_contract
    recorded = set()
    for key in p["reuse"]:
        if manifest:
            if archived_results.get(key) is not None:
                recorded.add(key)
        elif await redis.hexists(default_sharding.get_task_key(p["reuse"][key], workflow_id).encode(), b"result"):
            recorded.add(key)
    historical = decision_contract.historical_replay_problems(original, loaded, p["reuse"], recorded)
    if historical:
        raise HTTPException(status_code=400, detail=decision_contract.replay_refusal(historical))
    if required:
        await _hold_required_reuse(redis, workflow_id, manifest, archived_results, loaded, p, graph,
                                   request.reuse_items, required)

    changed = bool(request.workflow is not None and (p["changed"] or p["added"] or p["removed"]))
    new_id = f"workflow-{uuid.uuid4()}"
    plan_fields = {
        b"replay_of": workflow_id.encode(),
        b"from_task": (request.from_task or "").encode(),
        b"definition_changed": b"1" if changed else b"0",
        b"from_version": str(from_version).encode(),
        b"version_commit": version_commit.encode(),
        b"changes": json.dumps({k: p[k] for k in ("changed", "added", "removed")}).encode(),
        b"reuse": json.dumps(p["reuse"]).encode(),
        b"rerun": json.dumps(p["rerun"]).encode(),
        b"check": json.dumps(p["check"]).encode(),
        b"forced": json.dumps([] if request.reuse_items else p["forced"]).encode(),
        b"reuse_items": b"1" if request.reuse_items else b"0",
        # an archived original: the reused results travel with the plan
        b"reuse_results": json.dumps({k: archived_results[k] for k in p["reuse"] if k in archived_results}).encode(),
        b"reuse_origins": json.dumps({k: archived_origins[k] for k in p["reuse"] if k in archived_origins}).encode(),
    }
    if required:
        # the names that must be reused or refused at dispatch, with their digest, and a separate
        # record of both - written together; a dispatch that finds them disagreeing, or one of them
        # gone, refuses (core/required_reuse.stored / verify)
        names, digest, marker = required_reuse.stored(required)
        plan_fields.update({b"require_reuse": names, b"require_reuse_sha256": digest})
        async with redis.pipeline(transaction=True) as tx:
            tx.hset(replay.plan_key(new_id), mapping=plan_fields)
            tx.set(required_reuse.marker_key(new_id), marker)
            await tx.execute()
    else:
        await redis.hset(replay.plan_key(new_id), mapping=plan_fields)
    if manifest:   # the archived manifest is immutable: lineage marker in the archive
        await get_archive().add_replay(workflow_id, new_id)
    else:
        await redis.zadd(replay.replays_key(workflow_id), {new_id.encode(): time.time()})
        await EventStore(redis).store_event(
            event_type=EventType.WORKFLOW_REPLAYED, workflow_id=workflow_id, level=EventLevel.IMPORTANT,
            data={"replay_id": new_id, "from_task": request.from_task, "definition_changed": changed,
                  "rerun": p["rerun"], "reused": sorted(p["reuse"]), "check": p["check"],
                  **({"require_reuse": required} if required else {})})
    await _enqueue(redis, new_raw, new_id, {"replay_of": workflow_id}, await labels_of(redis, workflow_id))
    # rerun: scheduled to run (a validation may still skip it); reused: planned
    # reuse (runs if its evidence is gone); check: may run, by its recorded input
    answer = {"workflow_id": new_id, "replay_of": workflow_id, "status": "submitted",
              "rerun": p["rerun"], "reused": sorted(p["reuse"]), "check": p["check"],
              "version": from_version, "reuse_items": request.reuse_items, "definition_changed": changed,
              "changed": p["changed"], "added": p["added"], "removed": p["removed"]}
    if required:
        answer["require_reuse"] = required          # the confirmation: held, exactly these names
    return answer


async def _hold_required_reuse(redis, workflow_id: str, manifest: Optional[Dict[str, Any]],
                               archived_results: Dict[str, Any], loaded: Dict[str, Any], p: Dict[str, Any],
                               graph, reuse_items: bool, required: List[str]) -> None:
    """Refuse a protected replay that cannot be held, before anything is submitted: names this
    replay's plan runs, or that are no task or completed instance of the original, or whose
    original result cannot be read now (422); a DependencyWorker that would not hold the
    requirement (409), or none at all (503). docs/features/replay.md, "Required reuse"."""
    new_tasks = {t.get("key", t["id"]): t for t in loaded.get("tasks", [])}
    # the original's map and loop instances, by name -> status
    instances: Dict[str, Optional[str]] = {}
    if manifest:
        for t in manifest["tasks"]:
            key = t.get("key") or ""
            if required_reuse.instance_base(key):
                instances[key] = t["state"].get("status")
    elif graph:
        for t in graph.tasks:
            key = t.get("key") or ""
            if required_reuse.instance_base(key):
                raw = await redis.hget(default_sharding.get_task_key(t["id"], workflow_id).encode(), b"status")
                instances[key] = raw.decode() if raw else None
    # the evidence of those reused at once: their result and what it refers to, readable now
    evidence: Dict[str, Optional[str]] = {}
    files_of = {t["key"]: t["state"].get("files") for t in manifest["tasks"]} if manifest else {}
    for name in required:
        if name not in p["reuse"]:
            continue
        if manifest:
            value, files = archived_results.get(name), files_of.get(name)
            present = name in archived_results and value is not None
        else:
            raw, files = await redis.hmget(default_sharding.get_task_key(p["reuse"][name], workflow_id).encode(),
                                           b"result", b"files")
            present = raw is not None
            try:
                value = json.loads(raw) if raw is not None else None
            except ValueError:
                value = None
        evidence[name] = (await replay.missing_evidence(redis, value, files)) if present \
            else "the original's result is gone"
    refused = required_reuse.refusals(required, new_tasks, p, instances, reuse_items=reuse_items,
                                      evidence=evidence)
    if refused:
        raise HTTPException(status_code=422, detail={
            "message": "Required reuse cannot be held - nothing was submitted", "refused": refused})
    from ...core.worker_registry import list_workers
    deps = [w for w in await list_workers(redis) if w.get("worker_type") == "dependency"]
    if not deps:
        raise HTTPException(status_code=503, detail="No DependencyWorker is running - a replay with "
                                                    "require_reuse is not accepted (nothing was submitted)")
    lacking = sorted(w.get("worker_id") or w.get("key") or "?" for w in deps
                     if required_reuse.FEATURE not in (w.get("features") or "").split(","))
    if lacking:
        raise HTTPException(status_code=409, detail={
            "message": "A DependencyWorker without required reuse is running - it would not hold the "
                       "requirement; nothing was submitted", "workers": lacking})


@router.get("/{workflow_id}/required-reuse")
async def required_reuse_outcome(workflow_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """What became of each name a replay required to be reused (live or archived): reused (with
    the producing run and task, and the run it came through), refused (with the reason), a
    control-flow outcome, not reached - and `satisfied`, all reused. 404: no such replay."""
    unverifiable = lambda problem: HTTPException(status_code=409, detail={   # noqa: E731
        "message": "The replay's required reuse cannot be verified - no outcome is reported", "problem": problem})
    # both live records read on their own: either may be of another Redis type, and the separate
    # record may survive a plan that is gone - inconsistent storage (409), not a server error
    # or an absence; absent both, the run is looked up in the archive (404 only if it is no
    # replay with require_reuse anywhere)
    try:
        raw = await redis.hgetall(replay.plan_key(workflow_id))
    except Exception as e:
        raise unverifiable(f"its plan cannot be read ({type(e).__name__})")
    try:
        marker = await redis.get(required_reuse.marker_key(workflow_id))
    except Exception as e:
        raise unverifiable(f"its separate record cannot be read ({type(e).__name__})")
    plan = {k.decode(errors="replace"): v for k, v in raw.items()}          # values as stored (verified below)
    manifest = None
    if not plan and marker is None:
        manifest = await archived_run(workflow_id)
        lineage = (manifest or {}).get("lineage") or {}
        plan, marker = lineage.get("plan") or {}, lineage.get("required_reuse")
    stored = (plan.get("require_reuse"), plan.get("require_reuse_sha256"), marker)
    if stored == (None, None, None):
        raise HTTPException(status_code=404, detail=f"{workflow_id} is no replay with require_reuse")
    found, problem = required_reuse.verify(*stored)
    if problem:
        raise unverifiable(problem)
    names = [n for n in json.loads(required_reuse._text(plan["require_reuse"]))]
    replay_of = plan.get("replay_of")
    replay_of = replay_of.decode(errors="replace") if isinstance(replay_of, bytes) else replay_of
    states: Dict[str, Dict[str, Any]] = {}
    if manifest:
        status = manifest["status"]
        for t in manifest["tasks"]:
            if t.get("key"):
                states[t["key"]] = {**{k: v for k, v in t["state"].items() if k != "result"}, "task_id": t["task_id"]}
    else:
        status = await get_workflow_status(redis, workflow_id)
        graph = await run_graph.load(redis, workflow_id)
        for t in (graph.tasks if graph else []):
            h = await redis.hgetall(default_sharding.get_task_key(t["id"], workflow_id).encode())
            states[t.get("key") or t["id"]] = {k.decode(): v.decode() for k, v in h.items() if k != b"result"} \
                | {"task_id": t["id"]}
    foreign = required_reuse.foreign_outcomes(names, states)
    if foreign:
        raise unverifiable("tasks refused for required reuse are not among the stored names: " + ", ".join(foreign))
    run_counts = {"tasks": len(states), "reused": sum(1 for s in states.values() if s.get("reused_from")),
                  "refused": sum(1 for s in states.values() if s.get("required_reuse") == "refused")}
    return {"workflow_id": workflow_id, "replay_of": replay_of,
            **required_reuse.summary(names, {n: states.get(n) for n in names},
                                     finished=status in replay.FINISHED, run_counts=run_counts)}


@router.get("/{workflow_id}/diff/{other_id}")
async def diff_workflows(workflow_id: str, other_id: str, scope: str = "outputs",
                         ignore: Optional[List[str]] = Query(None), only: str = "changed",
                         redis: aioredis.Redis = Depends(get_redis)):
    """Compare run A (`workflow_id`) with run B (`other_id`), live or archived,
    task by task (docs/decisions/diff.md): per task what differs (definition,
    input fingerprint, output, files read and written, status) and why, the
    root divergences, and an outcome for `scope` (result | checks | outputs |
    all): same / different / inconclusive, with the CLI's exit code. `ignore`:
    task keys to leave out (glob; brackets literal - fetch[*]); `only`:
    changed (default) or all tasks."""
    from ...core.diff import diff_runs
    if only not in ("changed", "all"):
        raise HTTPException(status_code=422, detail="only must be 'changed' or 'all'")
    try:
        return await diff_runs(redis, workflow_id, other_id, scope=scope, ignore=ignore or [],
                               only_changed=only == "changed")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/{workflow_id}/diff/{other_id}/tasks/{key:path}")
async def diff_workflow_task(workflow_id: str, other_id: str, key: str, redis: aioredis.Redis = Depends(get_redis)):
    """The values of one task (by its name, e.g. fetch[3]) in both runs and how
    they differ: JSON as paths, text as a line diff; bounded in size."""
    from ...core.diff import task_values
    try:
        return await task_values(redis, workflow_id, other_id, key)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


class ExportRequest(BaseModel):
    format: str = Field("prov-json", description="prov-json | prov-n | prov-jsonld | prov-o | ro-crate")
    license: Optional[str] = Field(None, description="ro-crate: the crate's license - a URL or a text")
    profile: str = Field("metadata", description="metadata (structure, pseudonyms, keyed digests) | full | "
                                                 "redacted (full under `redaction` rules)")
    redaction: Optional[Dict[str, Any]] = Field(None, description="The redacted profile's rules: fields, "
                                                "remove_fields, patterns, replacement, withhold_files, "
                                                "keep_binary_files (docs/features/export.md)")
    key: Optional[str] = Field(None, description="Base64 key for pseudonyms and keyed digests - the same key "
                                                 "makes exports comparable; default: a fresh one per export")


async def _export(redis, workflow_id: str, fmt: str, profile: str, key: Optional[bytes],
                  license: Optional[str] = None, redaction: Optional[Dict[str, Any]] = None) -> Response:
    from ...core import export
    from ...core.redaction import Rules
    if fmt not in export.FORMATS and fmt != "ro-crate":
        raise HTTPException(status_code=422,
                            detail=f"format must be one of {', '.join(list(export.FORMATS) + ['ro-crate'])}")
    if profile == "redacted" and redaction is None:
        raise HTTPException(status_code=422, detail="the redacted profile needs rules: POST with `redaction`")
    import secrets
    key = key or secrets.token_bytes(32)          # one key for the document and its file name
    # the download's name: the run id keyed outside `full`, like inside (audit 0.5.6, X6)
    shown = export._Names(profile, key).run(workflow_id) if profile in export.PROFILES else workflow_id
    try:
        rules = Rules(redaction) if redaction is not None else None
        if fmt == "ro-crate":
            from ...core.crate import crate_bytes
            body = await crate_bytes(redis, workflow_id, profile, key, license=license, rules=rules)
            return Response(content=body, media_type="application/zip", headers={
                "Content-Disposition": f'attachment; filename="{shown}.{profile}.crate.zip"'})
        doc = await export.export_run(redis, workflow_id, profile, key, rules)
        body = export.serialize(doc, fmt)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except export.FormatUnavailable as e:
        raise HTTPException(status_code=501, detail=str(e))
    _, _, media, ending = export.FORMATS[fmt]
    return Response(content=body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{shown}.{profile}.{ending}"'})


@router.get("/{workflow_id}/export")
async def export_workflow(workflow_id: str, format: str = "prov-json", profile: str = "metadata",
                          license: Optional[str] = None, redis: aioredis.Redis = Depends(get_redis)):
    """The run as W3C PROV (docs/features/export.md) - reconstructed from its
    records, live or archived. `profile=metadata` (default): the structure,
    names as pseudonyms, digests keyed with a fresh key; `full`: everything
    recorded. A key of your own (to compare exports): POST."""
    return await _export(redis, workflow_id, format, profile, None, license)


@router.post("/{workflow_id}/export")
async def export_workflow_with_key(workflow_id: str, request: ExportRequest,
                                   redis: aioredis.Redis = Depends(get_redis)):
    """As GET, with a key of your own in the body - never in a URL - and the
    `redacted` profile's rules (`redaction`)."""
    import base64
    try:
        key = base64.b64decode(request.key, validate=True) if request.key else None
    except Exception:
        raise HTTPException(status_code=422, detail="key must be base64")
    if key is not None and len(key) < 16:
        raise HTTPException(status_code=422, detail="key: at least 16 bytes")
    return await _export(redis, workflow_id, request.format, request.profile, key, request.license,
                         request.redaction)


@router.get("/{workflow_id}/lineage")
async def workflow_lineage(workflow_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """Where a run comes from (replay_of chain, oldest first) and its replays."""
    state_key = lambda wf: default_sharding.get_workflow_key("state", wf).encode()
    if not await redis.exists(state_key(workflow_id)) and not await archived_run(workflow_id):
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found")

    async def describe(wf):
        st = {k.decode(): v.decode() for k, v in (await redis.hgetall(state_key(wf))).items()}
        if not st:
            manifest = await archived_run(wf)
            if manifest:
                st = {k: str(v) for k, v in manifest["state"].items()} | {"archived": "1"}
        return {k: st.get(k) for k in ("workflow_id", "name", "status", "submitted_at", "replay_of", "archived",
                                       "replay_from_task", "replay_of_task", "replay_definition_changed",
                                       "reused_tasks")
                if st.get(k)} | {"workflow_id": wf}

    ancestors, current = [], await describe(workflow_id)
    seen = {workflow_id}
    while current.get("replay_of") and current["replay_of"] not in seen:
        seen.add(current["replay_of"])
        current = await describe(current["replay_of"])
        ancestors.insert(0, current)
    replay_ids = [m.decode() for m in await redis.zrange(replay.replays_key(workflow_id), 0, -1)]
    archive = get_archive()
    archived_self = await archived_run(workflow_id)
    if archived_self:
        replay_ids += archived_self["lineage"].get("replays") or []
    if archive:
        replay_ids += await archive.replays_of(workflow_id)
    replays = [await describe(m) for m in dict.fromkeys(replay_ids)]
    plan_raw = await redis.hgetall(replay.plan_key(workflow_id))
    if not plan_raw and archived_self and archived_self["lineage"].get("plan"):
        plan_raw = {k.encode(): v.encode() for k, v in archived_self["lineage"]["plan"].items()}
    return {"workflow": await describe(workflow_id), "ancestors": ancestors, "replays": replays,
            "changes": json.loads(plan_raw[b"changes"]) if plan_raw.get(b"changes") else None}


@router.get("/{workflow_id}")
async def get_workflow(
    workflow_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get workflow status and details"""

    # Get consolidated workflow state
    state_key = default_sharding.get_workflow_key("state", workflow_id)
    state_data = await redis.hgetall(state_key.encode())

    if not state_data:
        manifest = await archived_run(workflow_id)
        if not manifest:
            raise HTTPException(status_code=404, detail="Workflow not found")
        return {"workflow_id": workflow_id, "archived": True,
                "state": {k: str(v) for k, v in manifest["state"].items()},
                "data": {"workflow": manifest["definition"]}}

    # Get workflow data
    data_key = default_sharding.get_workflow_key("data", workflow_id)
    workflow_data = await redis.hgetall(data_key.encode())

    # Decode and combine
    result = {
        "workflow_id": workflow_id,
        "state": {k.decode(): v.decode() for k, v in state_data.items()},
    }

    if workflow_data:
        result["data"] = {
            k.decode(): json.loads(v.decode()) if k == b"workflow" else v.decode()
            for k, v in workflow_data.items()
        }

    return result


@router.get("/{workflow_id}/tasks")
async def get_workflow_tasks(
    workflow_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Get all tasks for a workflow"""

    # The run's tasks (core/run_graph.py)
    graph = await run_graph.load(redis, workflow_id)
    task_ids = set(await run_graph.task_ids(redis, workflow_id)) if graph else set()

    if not graph:
        # Not in Redis (any more): the archive (it used to SCAN the keyspace here)
        manifest = await archived_run(workflow_id)
        if manifest:
            tasks = [{"task_id": t["task_id"], **t["state"], "name": t["key"]} for t in manifest["tasks"]]
            return {"workflow_id": workflow_id, "archived": True, "task_count": len(tasks), "tasks": tasks}

    if not task_ids:
        return {"workflow_id": workflow_id, "tasks": []}

    # Task names as the author wrote them
    task_id_to_name = {t["id"]: t["name"] for t in graph.tasks if t.get("name")}

    # Get task details
    tasks = []
    for task_id in sorted(task_ids):
        task_key = default_sharding.get_task_key(task_id, workflow_id)
        task_data = await redis.hgetall(task_key.encode())
        # A task not dispatched yet has no state - list it as pending (it was
        # left out, so it had no id to look at or cancel)
        if not task_data:
            task_data = {b"status": b"pending", b"workflow_id": workflow_id.encode()}

        if task_data:
            decoded = {k.decode(): v.decode() for k, v in task_data.items()}
            for field in ("result", "error"):
                if field in decoded:
                    try:
                        decoded[field] = json.loads(decoded[field])
                    except json.JSONDecodeError:
                        pass

            # Add task name from workflow definition if available
            task_obj = {
                "task_id": task_id,
                **decoded
            }
            if task_id in task_id_to_name:
                task_obj["name"] = task_id_to_name[task_id]

            tasks.append(task_obj)

    return {
        "workflow_id": workflow_id,
        "task_count": len(tasks),
        "tasks": tasks
    }


@router.get("/{workflow_id}/tasks/{task_id}/dependencies")
async def get_task_dependencies(
    workflow_id: str,
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """The task ids a task depends on (the task by its id or its name)."""
    graph = await run_graph.load(redis, workflow_id)
    if not graph:
        raise HTTPException(status_code=404, detail="Workflow not found")
    internal = graph.id_of(task_id) or next((t["id"] for t in graph.tasks if t.get("name") == task_id), None)
    if not internal:
        raise HTTPException(status_code=404, detail="Task not found in workflow")
    return {"task_id": task_id, "workflow_id": workflow_id, "dependencies": graph.deps(internal)}


@router.get("/{workflow_id}/tasks/{task_id}/dependents")
async def get_task_dependents(
    workflow_id: str,
    task_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """The names of the tasks that depend on a task (the task by its id or its
    name - a name used to match nothing: dependencies are stored by id)."""
    graph = await run_graph.load(redis, workflow_id)
    if not graph:
        raise HTTPException(status_code=404, detail="Workflow not found")
    internal = graph.id_of(task_id) or next((t["id"] for t in graph.tasks if t.get("name") == task_id), None)
    dependents = [(graph.task(d) or {}).get("name") or d for d in graph.dependents(internal)] if internal else []
    return {"task_id": task_id, "workflow_id": workflow_id, "dependents": dependents}


# ---------------------------------------------------------------- the run's history (core/commits.py)

class AddTasksRequest(BaseModel):
    """Tasks to add to a running workflow"""
    tasks: List[Dict[str, Any]] = Field(..., description="Tasks as in a workflow definition; "
                                        "they may depend on existing tasks")
    author: Optional[str] = Field(None, max_length=200,
                                  description="Who adds them (an agent, a person) - recorded in the commit")


async def _check_added_tasks(workflow_id: str, graph, raw_tasks: Any, already: Optional[List[str]] = None,
                             conflicts: Optional[List[str]] = None):
    """Transform and validate tasks to add: (tasks, errors, warnings). Keys must
    be new - a task the run has already with the same definition is listed in
    `already` and not added again (an agent's retried or replayed call), one
    with another definition in `conflicts`; dependencies may name existing
    tasks; the whole graph is validated as it will be (references, cycles, join
    rules, parameters)."""
    import copy
    from ...workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    from ...workers.base import WorkerConfig

    if not isinstance(raw_tasks, list) or not raw_tasks:
        return [], ["Give at least one task"], []
    worker = WorkflowLoaderWorkerV2(WorkerConfig(
        worker_type="workflow_loader", worker_id="validation_worker", consumer_group="validation",
        redis_url="redis://localhost:6379", batch_size=1))       # not used: no Redis needed
    existing = graph.keys
    errors: List[str] = []
    new_keys: Dict[str, str] = {}
    added = []
    from ...core import naming
    warnings: List[str] = []
    for idx, raw in enumerate(raw_tasks):
        key, naming_errors, naming_warnings = naming.resolve(raw)
        errors += naming_errors
        warnings += naming_warnings
        if not isinstance(key, str) or not key:
            errors.append(f"Task at index {idx} needs a name")
            continue
        if key in existing:
            same = False
            try:
                candidate = await worker.transform_task(copy.deepcopy(raw), workflow_id)
                key_of = {v: k for k, v in existing.items()}
                candidate["dependencies"] = [existing.get(d, new_keys.get(d, d))
                                             for d in candidate.get("dependencies") or []]
                same = replay._signature(candidate, key_of) == replay._signature(graph.task(existing[key]) or {}, key_of)
            except Exception:
                pass
            if same and already is not None:
                already.append(key)
                continue
            if conflicts is not None:
                conflicts.append(key)
            errors.append(f"Task {key}: the workflow has a task '{key}' already, defined differently")
        elif key in new_keys:
            errors.append(f"Task {key}: given twice")
        elif "[" in key or "#" in key:
            errors.append(f"Task {key}: '[' and '#' are reserved in task names (map and loop instances)")
        try:
            task = await worker.transform_task(copy.deepcopy(raw), workflow_id)
        except Exception as e:                              # unknown type, ...
            errors.append(getattr(e, "validation_errors", None) and "; ".join(e.validation_errors) or str(e))
            continue
        task["origin"] = "added"
        new_keys[key] = task["id"]
        added.append(task)
    if errors:
        return [], errors, []
    ids = {**existing, **new_keys}
    known = set(graph.task_ids) | set(new_keys.values())
    for task in added:
        deps = [ids.get(d, d) for d in task.get("dependencies") or []]
        for d in deps:
            if d not in known:
                errors.append(f"Task {task['key']}: depends on unknown task '{d}'")
        task["dependencies"] = deps
        # an addition only adds: cancelling the run's own tasks once its join
        # fires would stop work the definition started - a task an agent
        # writes cancelled a running analysis (audit 0.5.6, A1)
        if task.get("cancel_remaining") and any(d in graph.task_ids for d in deps):
            errors.append(f"Task {task['key']}: cancel_remaining on tasks the run has already - "
                          f"an added task may only cancel tasks added with it")
    limit = worker.loader_config.MAX_TASKS_PER_WORKFLOW
    if len(graph.task_ids) + len(added) > limit:
        errors.append(f"The workflow would have {len(graph.task_ids) + len(added)} tasks (limit {limit})")
    if errors:
        return [], errors, []
    errors = worker.validate_workflow({"name": graph.definition.get("name") or "workflow",
                                       "tasks": list(graph.tasks) + added})
    return added, errors, warnings + worker.last_warnings


async def _announce_added(redis, workflow_id: str, commit: str, task_ids: List[str]) -> None:
    """Index added tasks (the task -> workflow lookup, another hash slot than the
    commit) and tell the DependencyWorker - it decides them (their dependencies
    may be done). Safe to repeat."""
    await run_graph.index_tasks(redis, workflow_id, task_ids)
    await redis.xadd(
        default_sharding.get_stream_key("workflow:tasks_added", workflow_id).encode(),
        {b"workflow_id": workflow_id.encode(), b"commit": commit.encode(),
         b"task_ids": json.dumps(task_ids).encode(),
         b"timestamp": datetime.utcnow().isoformat().encode()})


@router.post("/{workflow_id}/tasks")
async def add_tasks(
    workflow_id: str,
    request: AddTasksRequest,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Add tasks to a running workflow - a commit on its history.

    The tasks may depend on existing tasks (by their names);
    they run as soon as their join rules allow. Only for a running, waiting or
    scheduled workflow: a finished one is continued by resume (failed) or
    replay (a branch). The commit records the author.
    """
    from ...core import commits

    status = await get_workflow_status(redis, workflow_id)
    if not status:
        if await archived_run(workflow_id):
            raise HTTPException(status_code=409, detail="The workflow is finished (archived)")
        raise HTTPException(status_code=404, detail="Workflow not found")
    if status not in commits.ADDABLE_STATUSES:
        raise HTTPException(status_code=409, detail=str(commits.NotAddable(status)))

    for _ in range(5):                      # HEAD moved: validate against the new graph
        # the head first, then the graph: read the other way round, an add
        # committed in between was validated against the old graph but passed
        # the compare-and-set with the new head - two concurrent adds of one
        # task both committed it
        parent = await commits.ensure_definition_commit(redis, workflow_id)
        graph = await run_graph.load(redis, workflow_id)
        already, conflicts = [], []
        tasks, errors, warnings = await _check_added_tasks(workflow_id, graph, request.tasks, already, conflicts)
        if errors:
            raise HTTPException(status_code=409 if conflicts else 422,
                                detail={"message": "Tasks not added", "errors": errors, "warnings": warnings})
        if not tasks:                       # every task is there already, the same: nothing to commit
            address, version = await commits.head(redis, workflow_id)
            # ... but the add that committed them may have failed after the commit
            # (indexing, announcing - the caller got an error and retried): index
            # and announce them again - deciding them is idempotent. Returned
            # "already" alone, they were never decided (audit 0.5.6, A3)
            ids = [graph.id_of(k) for k in already if graph.id_of(k)]
            if ids:
                await _announce_added(redis, workflow_id, address, ids)
            return {"workflow_id": workflow_id, "version": version, "commit": address, "tasks": [],
                    "already": already, "warnings": warnings}
        try:
            address, version = await commits.commit_nodes(
                redis, workflow_id, parent, tasks, {"kind": "added", "author": request.author or "api"})
            break
        except commits.CommitConflict:
            continue
        except commits.NotAddable as e:
            raise HTTPException(status_code=409, detail=str(e))
        except ValueError as e:                             # limits
            raise HTTPException(status_code=422, detail={"message": "Tasks not added", "errors": [str(e)]})
    else:
        raise HTTPException(status_code=409, detail="The workflow changed too often meanwhile - try again")

    await _announce_added(redis, workflow_id, address, [t["id"] for t in tasks])
    return {
        "workflow_id": workflow_id,
        "version": version,
        "commit": address,
        "tasks": [{"name": t["key"], "task_id": t["id"]} for t in tasks],
        "already": already,
        "warnings": warnings,
    }


class SignalRequest(BaseModel):
    """A signal sent to a workflow from outside"""
    payload: Dict[str, Any] = Field(default_factory=dict, description="Data the waiting task receives")
    sender: Optional[str] = Field(None, max_length=200, description="Who sends it (recorded)")


@router.post("/{workflow_id}/signals/{name}")
async def send_signal(
    workflow_id: str,
    name: str,
    request: Optional[SignalRequest] = None,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Send a signal to a running workflow - e.g. a person approving a step a
    `signal/wait` task waits for. Delivered like a `signal/send` task; if no
    task waits for it yet, it is kept until one does."""
    from ...core import signals
    request = request or SignalRequest()
    if not signals.NAME.match(name):
        raise HTTPException(status_code=422, detail="Signal names: letters, digits, . _ : - (up to 200)")
    status = await get_workflow_status(redis, workflow_id)
    if not status:
        if await archived_run(workflow_id):
            raise HTTPException(status_code=409, detail="The workflow is finished (archived)")
        raise HTTPException(status_code=404, detail="Workflow not found")
    if status in TERMINAL_WORKFLOW_STATUSES:
        raise HTTPException(status_code=409, detail=f"Workflow already finished: {status}")
    waiting = await redis.scard(default_sharding.get_signal_key("waiters", workflow_id, name).encode())
    entry = await signals.deliver(redis, workflow_id, name, request.payload,
                                  sender=f"api:{request.sender or 'unknown'}")
    return {
        "workflow_id": workflow_id,
        "signal": name,
        "entry": entry,
        "waiting_tasks": waiting,
        "message": (f"Delivered to {waiting} waiting task(s)" if waiting
                    else "No task waits for it yet - kept until one does"),
    }


async def _history_reader(redis, workflow_id: str):
    """Redis for a live run, the archived manifest's view for an archived one."""
    from ...core.archive import ManifestRedis
    if await redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(), b"workflow"):
        return redis
    manifest = await archived_run(workflow_id)
    if not manifest:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return ManifestRedis(manifest)


async def _run_manifest(redis, workflow_id: str):
    """(manifest, blob reader) of a run - live (built from Redis, also a run refused
    by validation: only its state) or archived; 404 if there is no such run."""
    from ...core.archive import build_manifest
    live = (await redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(), b"workflow")
            or await redis.exists(default_sharding.get_workflow_key("state", workflow_id).encode()))
    if live:
        return await build_manifest(redis, workflow_id, events=False), redis
    manifest = await archived_run(workflow_id)
    if not manifest:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return manifest, None


@router.get("/{workflow_id}/result")
async def get_workflow_result(
    workflow_id: str,
    raw: bool = False,
    preview: int = 0,
    redis: aioredis.Redis = Depends(get_redis)
):
    """The run's result in full (the report shows a preview above 64 KB):
    {"from", "reference", "available", "value" | "reason" / "missing"}. `raw=true`
    gives only the value - a text as text, anything else as JSON - to open or save.
    `preview=N` (characters, at most 2000): instead of the value its beginning -
    `preview` (a text as it is, anything else as compact JSON), `size` (bytes of
    the whole), `kind` ("text" or "json"), `cut` - for a list of results."""
    from ...core.report import run_result_of
    manifest, reader = await _run_manifest(redis, workflow_id)
    result = await run_result_of(manifest, reader=reader, archive=get_archive())
    if preview > 0 and not raw:
        result = dict(result)
        if result.get("available"):
            value = result.pop("value")
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            limit = min(preview, 2000)
            result.update(preview=text[:limit], cut=len(text) > limit, size=len(text.encode("utf-8")),
                          kind="text" if isinstance(value, str) else "json")
        else:
            result.pop("value", None)       # the available parts of a partial result - not for a preview
        return result
    if not raw:
        return result
    if not result.get("available"):
        raise HTTPException(status_code=404, detail=result.get("reason") or f"not available: {result.get('missing')}")
    value = result["value"]
    if isinstance(value, str):
        return Response(content=value, media_type="text/plain; charset=utf-8")
    return Response(content=json.dumps(value, ensure_ascii=False, indent=2, default=str),
                    media_type="application/json; charset=utf-8")


@router.get("/{workflow_id}/agents")
async def get_workflow_agents(workflow_id: str, summary: bool = False, redis: aioredis.Redis = Depends(get_redis)):
    """The agents in a run, derived from what it recorded (core/agents.py): model
    tasks, agent programs run by shell tasks, tasks named by the rules in
    gleitzeit.yaml `agents:` - each with model, prompt, answer, tokens, tool
    calls, who used it; agent loops round by round; tasks added while it ran.
    `summary=true`: without prompts, answers and rounds."""
    from ...core.agents import agents_of
    manifest, reader = await _run_manifest(redis, workflow_id)
    return await agents_of(manifest, reader=reader, archive=get_archive(), summary=summary)


@router.get("/{workflow_id}/report")
async def get_workflow_report(
    workflow_id: str,
    format: str = "json",
    redis: aioredis.Redis = Depends(get_redis)
):
    """The run's report (docs/decisions/reports.md): what was submitted, the result,
    the outcome, every task, the history - computed from the run (live or
    archived). `format=markdown` gives it as Markdown."""
    from ...core.report import build_report, markdown
    if format not in ("json", "markdown"):
        raise HTTPException(status_code=400, detail="format must be json or markdown")
    manifest, reader = await _run_manifest(redis, workflow_id)
    report = await build_report(manifest, reader=reader, archive=get_archive())
    original = report["lineage"].get("replay_of")
    if original and report["run"].get("status") in TERMINAL_WORKFLOW_STATUSES:
        from ...core.diff import against_original              # a replay: what came out differently
        report["lineage"]["against_original"] = await against_original(redis, workflow_id, original)
    if format == "markdown":
        return Response(content=markdown(report), media_type="text/markdown; charset=utf-8")
    return report


@router.get("/{workflow_id}/history")
async def get_workflow_history(
    workflow_id: str,
    verify: bool = False,
    deep: bool = False,
    redis: aioredis.Redis = Depends(get_redis)
):
    """The run's versions, oldest first: v0 (the definition as submitted) and
    each commit on top - its cause (who added what), time and tasks.
    `verify=true` re-hashes the history (every object, the parent chain) and
    checks the run's evidence against its seals (docs/design/evidence.md);
    `deep=true` also re-hashes every value and file behind the digests."""
    from ...core import commits
    reader = await _history_reader(redis, workflow_id)
    graph = await run_graph.load(reader, workflow_id)
    by_address = {}
    if graph:
        for task in graph.tasks:
            by_address.setdefault(commits.node_address(task), task.get("key") or task["id"])
    versions = [{"version": c.get("version"), "commit": c["address"], "parent": c.get("parent"),
                 "cause": c.get("cause"), "time": c.get("time"), "definition": c.get("definition"),
                 "tasks": [by_address.get(n, n) for n in c.get("nodes", [])]}
                for c in await commits.history(reader, workflow_id)]
    result = {"workflow_id": workflow_id, "versions": versions}
    if verify:
        from ...core.archive import backup_status
        problems = await commits.verify_chain(reader, workflow_id)
        backup = await backup_status(reader, get_archive(), workflow_id)
        if backup.get("state") == "differs":
            problems.append(f"the backed-up head {backup['backed_up_head']} is not in this history")
        result["verified"] = not problems
        result["problems"] = problems
        result["backup"] = backup
        from ...core import evidence
        manifest, live = await _run_manifest(redis, workflow_id)
        result["evidence"] = await evidence.verify(manifest, live=live, archive=get_archive(), deep=deep)
        if live is not None:
            await evidence.record_outcome(redis, workflow_id, result["evidence"])
    return result


@router.get("/{workflow_id}/graph")
async def get_workflow_graph(
    workflow_id: str,
    version: Optional[int] = None,
    redis: aioredis.Redis = Depends(get_redis)
):
    """The run's graph at a version (default: HEAD) - its tasks, what each
    depends on (by task names), and which version added it."""
    from ...core import commits
    reader = await _history_reader(redis, workflow_id)
    graph = await commits.graph_at(reader, workflow_id, version)
    if graph is None:
        raise HTTPException(status_code=404, detail=f"No version {version}")
    keys = {t["id"]: t.get("key") or t["id"] for t in graph["tasks"]}
    graph["tasks"] = [{"name": keys[t["id"]], "task_id": t["id"], "type": t.get("type"), "method": t.get("method"),
                       "depends_on": [keys.get(d, d) for d in t.get("dependencies") or []],
                       **({"join": t["join"]} if "join" in t else {}),
                       **({"map": t["map"], "max_items": t.get("max_items")} if "map" in t else {}),
                       **({"instance_of": keys.get(t["template"], t["template"]), "item_index": t.get("item_index")}
                          if t.get("template") else {}),
                       **({"scope": t["scope"]} if t.get("scope") else {}),
                       "origin": t.get("origin", "definition"), "version": t["version"]}
                      for t in graph["tasks"]]
    return {"workflow_id": workflow_id, **graph}


@router.post("/{workflow_id}/retry")
async def retry_workflow(
    workflow_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Resume a failed workflow: run all its failed tasks again, then the tasks
    that were blocked because of them."""
    try:
        retried = await request_resume(redis, workflow_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except SnapshotError as e:                 # a sealed run whose evidence could not be kept
        raise HTTPException(status_code=409, detail=str(e))
    except ResumeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "workflow_id": workflow_id,
        "status": "retrying",
        "retried_tasks": retried,
        "message": f"Retrying {len(retried)} failed task(s)",
    }


async def cancel_run(redis, workflow_id: str, reason: str = "user_requested") -> int:
    """Cancel a run: final status `cancelled`; the DependencyWorker cancels its
    open tasks (workflow:cancelled), and workers stop tasks that are running.
    Returns how many tasks were still open - counted before the cancel goes
    out: counted after it, the DependencyWorker had already cancelled some (12
    open tasks were reported as 3)."""
    state_key = default_sharding.get_workflow_key("state", workflow_id)
    ids = await run_graph.task_ids(redis, workflow_id)
    pipe = redis.pipeline(transaction=False)
    for task_id in ids:
        pipe.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
    open_tasks = sum(1 for status in await pipe.execute()
                     if not status or status.decode() not in TASK_FINAL)
    await mark_finished(redis, workflow_id, status="cancelled")
    await redis.delete(default_sharding.get_workflow_key("paused:parked", workflow_id).encode())
    await redis.hset(
        state_key.encode(),
        mapping={
            b"status": b"cancelled",
            b"cancelled_at": datetime.utcnow().isoformat().encode(),
            b"cancelled_reason": reason.encode(),
        }
    )
    await redis.xadd(
        default_sharding.get_stream_key("workflow:cancelled", workflow_id).encode(),
        {
            b"workflow_id": workflow_id.encode(),
            b"reason": reason.encode(),
            b"timestamp": datetime.utcnow().isoformat().encode()
        }
    )
    return open_tasks


@router.post("/{workflow_id}/cancel")
async def cancel_workflow(
    workflow_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Cancel a running workflow and all its tasks"""
    status = await get_workflow_status(redis, workflow_id)
    if not status:
        raise HTTPException(status_code=404, detail="Workflow not found")
    # A finished run stays as it ended (a completed run could be turned into
    # "cancelled" afterwards)
    if status in TERMINAL_WORKFLOW_STATUSES:
        raise HTTPException(status_code=409, detail=f"Workflow already finished: {status}")

    cancelled_count = await cancel_run(redis, workflow_id)
    return {
        "workflow_id": workflow_id,
        "status": "cancelled",
        "tasks_cancelled": cancelled_count,
        "message": f"Workflow cancelled successfully, {cancelled_count} tasks were cancelled"
    }


class PauseRequest(BaseModel):
    by: Optional[str] = Field(None, description="Who pauses or resumes it (recorded; a name the caller gives)")
    reason: Optional[str] = Field(None, description="Why (recorded) - pause only")


@router.post("/{workflow_id}/pause")
async def pause_workflow(workflow_id: str, request: Optional[PauseRequest] = None,
                         redis: aioredis.Redis = Depends(get_redis)):
    """Pause a running workflow: no new task of it starts until it is resumed.
    Tasks running now finish; timers keep running and signals are received
    (core/pause.py)."""
    from ...core.pause import PauseError, pause_run
    request = request or PauseRequest()
    try:
        changed = await pause_run(redis, workflow_id, by=request.by or "", reason=request.reason or "")
    except LookupError:
        raise HTTPException(status_code=404, detail="Workflow not found")
    except PauseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"workflow_id": workflow_id, "status": "paused", "changed": changed,
            "message": "Paused - no new task starts until it is resumed" if changed else "Already paused"}


@router.post("/{workflow_id}/resume")
async def resume_workflow(workflow_id: str, request: Optional[PauseRequest] = None,
                          redis: aioredis.Redis = Depends(get_redis)):
    """Resume a paused workflow: tasks that became ready meanwhile start.
    (A failed workflow is run again with POST /retry.)"""
    from ...core.pause import PauseError, resume_run
    request = request or PauseRequest()
    try:
        sent = await resume_run(redis, workflow_id, by=request.by or "")
    except LookupError:
        raise HTTPException(status_code=404, detail="Workflow not found")
    except PauseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"workflow_id": workflow_id, "status": "running", "parked_tasks_sent": sent,
            "message": "Resumed"}


class ArchiveRequest(BaseModel):
    workflow_ids: Optional[List[str]] = Field(None, description="These runs (each must be finished)")
    finished_after: Optional[datetime] = Field(None, description="Runs finished at or after (ISO 8601; no zone: UTC)")
    finished_before: Optional[datetime] = Field(None, description="Runs finished at or before (ISO 8601; no zone: UTC)")
    older_than_hours: Optional[float] = Field(None, ge=0, description="Runs finished at least this long ago")
    status: Optional[List[str]] = Field(None, description="Only runs with these final statuses ('failed' includes cancelled)")
    all_finished: bool = Field(False, description="Every finished run (needed when nothing else selects)")
    dry_run: bool = Field(False, description="Only say which runs would be archived")
    limit: int = Field(100, ge=1, le=1000, description="At most this many in this call - call again for the rest")


def _epoch(value: Optional[datetime]) -> Optional[float]:
    if value is None:
        return None
    from datetime import timezone
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def _archive_or_503():
    archive = get_archive()
    if archive is None:
        raise HTTPException(status_code=503, detail="The archive is disabled (archive.enabled in gleitzeit.yaml)")
    return archive


@router.post("/archive")
async def archive_workflows(request: ArchiveRequest, redis: aioredis.Redis = Depends(get_redis)):
    """Archive finished runs now instead of after archive.keep_in_redis_days:
    each is written to the archive, read back, then removed from Redis - as the
    ArchiveWorker does (core/archive.archive_now). Select by ids, or by finish
    time / status (or all_finished). At most `limit` per call; `remaining`
    says how many selected runs are left for the next call."""
    from ...core.archive import archive_now, finished_runs
    selectors = (request.finished_after, request.finished_before, request.older_than_hours, request.status)
    if not request.workflow_ids and not request.all_finished and all(v is None for v in selectors):
        raise HTTPException(status_code=422, detail="Select runs: workflow_ids, finished_after / finished_before / "
                                                    "older_than_hours / status, or all_finished")
    archive = None if request.dry_run else _archive_or_503()
    if request.workflow_ids:
        selected = list(dict.fromkeys(request.workflow_ids))
    else:
        before = _epoch(request.finished_before)
        if request.older_than_hours is not None:
            cutoff = time.time() - request.older_than_hours * 3600
            before = cutoff if before is None else min(before, cutoff)
        selected = await finished_runs(redis, after=_epoch(request.finished_after), before=before,
                                       statuses=request.status)
    batch = selected[:request.limit]
    if request.dry_run:
        return {"dry_run": True, "selected": len(selected), "workflow_ids": batch,
                "remaining": len(selected) - len(batch)}
    result = await archive_now(redis, archive, batch, owner="api")
    return {"dry_run": False, "selected": len(selected), **result, "remaining": len(selected) - len(batch)}


@router.post("/{workflow_id}/archive")
async def archive_workflow(workflow_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """Archive one finished run now (see POST /workflows/archive)."""
    from ...core.archive import archive_now
    result = await archive_now(redis, _archive_or_503(), [workflow_id], owner="api")
    if workflow_id in result["archived"]:
        return {"workflow_id": workflow_id, "status": "archived", "message": "Archived and removed from Redis"}
    why = result["skipped"].get(workflow_id)
    if why == "already archived":
        return {"workflow_id": workflow_id, "status": "archived", "message": "Already archived"}
    if why == "not found":
        raise HTTPException(status_code=404, detail="Workflow not found")
    if why:
        raise HTTPException(status_code=409, detail=f"Not archived: {why}")
    raise HTTPException(status_code=500, detail=f"Archiving failed (the run stays in Redis): {result['failed'].get(workflow_id)}")


@router.delete("/{workflow_id}")
async def delete_workflow(
    workflow_id: str,
    redis: aioredis.Redis = Depends(get_redis)
):
    """
    Delete a workflow and all its data from Redis (every key of the run and its
    entries in shared indexes - core/archive.delete_run). An archived copy, if
    any, is not touched. This cannot be undone.
    """
    state_key = default_sharding.get_workflow_key("state", workflow_id)
    if not await redis.exists(state_key.encode()):
        raise HTTPException(status_code=404, detail="Workflow not found")
    task_count = len(await run_graph.task_ids(redis, workflow_id))
    deleted = await delete_run(redis, workflow_id)
    return {
        "workflow_id": workflow_id,
        "status": "deleted",
        "deleted_tasks": task_count,
        "deleted_keys": deleted,
        "message": "Workflow and all associated data deleted successfully"
    }

@router.get("/{workflow_id}/events")
async def get_workflow_events(
    workflow_id: str,
    limit: int = 100,
    event_types: Optional[str] = None,
    redis: aioredis.Redis = Depends(get_redis)
):
    """Workflow and task events for the timeline (no cache), newest first.

    event_types: comma-separated filter (e.g. "task:completed,task:failed");
    either spelling matches - events from the event stream are named
    "task:completed", the ones made from a task's state "task_completed";
    limit: at most this many (both were accepted by the client but ignored).
    """
    def spelling(event_type: str) -> str:
        return event_type.replace(":", "_", 1)

    wanted = {spelling(t.strip()) for t in event_types.split(",") if t.strip()} if event_types else None

    def select(items):
        if wanted:
            items = [e for e in items if spelling(e.get("type") or "") in wanted]
        return items[:max(1, limit)]

    # Look for events in the event stream
    events = []

    async def task_names():
        """{task id: name} - stored events carry the task's id (it used to be dropped
        here, so no event could be put with its task)."""
        try:
            reader = await _history_reader(redis, workflow_id)
            return {v: k for k, v in (await run_graph.task_keys(reader, workflow_id)).items()}
        except Exception:
            return {}
    names = None

    # Try to construct event stream key directly using sharding
    try:
        # Try the sharded key first (EventStore pattern)
        shard = default_sharding.get_shard(workflow_id)
        direct_stream_key = f"{{shard:{shard}}}:events:{workflow_id}"

        # Check if this key exists
        exists = await redis.exists(direct_stream_key.encode())
        if exists:
            event_stream_key = direct_stream_key.encode()
        else:
            event_stream_key = None
    except Exception as e:
        logger.warning(f"Direct key lookup failed: {e}")
        event_stream_key = None

    # Not in Redis: the archived run's events (newest first, like XREVRANGE)
    if not event_stream_key:
        manifest = await archived_run(workflow_id)
        if manifest:
            for entry in reversed(manifest.get("events", [])[-100:]):
                try:
                    data = json.loads(entry.get("data") or "{}")
                except ValueError:
                    data = {}
                names = names if names is not None else await task_names()
                task_id = entry.get("task_id") or None
                events.append({"type": entry.get("event_type", "unknown"), "timestamp": entry.get("timestamp", ""),
                               "data": data, "message_id": entry.get("id"), "source": "workflow",
                               **({"task_id": task_id, "task_name": names.get(task_id)} if task_id else {})})
            events = select(events)
            return {"workflow_id": workflow_id, "archived": True, "events": events, "count": len(events)}

    # Read events from the stream if found
    if event_stream_key:
        try:
            # Read all events from the stream (limit to last 100)
            stream_data = await redis.xrevrange(
                event_stream_key,
                count=100
            )

            for msg_id, data in stream_data:
                try:
                    # Parse event data
                    event_type = data.get(b"event_type", b"unknown").decode()
                    timestamp = data.get(b"timestamp", b"").decode()

                    # Parse event data JSON if present
                    event_data = {}
                    if b"data" in data:
                        try:
                            event_data = json.loads(data[b"data"].decode())
                        except:
                            pass

                    task_id = (data.get(b"task_id") or b"").decode() or None
                    if task_id and names is None:
                        names = await task_names()
                    events.append({
                        "type": event_type,
                        "timestamp": timestamp,
                        "data": event_data,
                        "message_id": msg_id.decode(),
                        "source": "workflow",
                        **({"task_id": task_id, "task_name": (names or {}).get(task_id)} if task_id else {})
                    })
                except Exception as e:
                    logger.warning(f"Error parsing event: {e}")
                    continue

        except Exception as e:
            logger.warning(f"Error reading events from stream {event_stream_key}: {e}")

    # If no events found in stream, create synthetic events from workflow state
    if not events:
        # Get workflow state
        state_key = default_sharding.get_workflow_key("state", workflow_id)
        state = await redis.hgetall(state_key.encode())

        if state:
            # Add workflow submission event
            if state.get(b"submitted_at"):
                events.append({
                    "type": "workflow_submitted",
                    "timestamp": state.get(b"submitted_at").decode(),
                    "data": {"workflow_id": workflow_id, "status": "pending"},
                    "source": "workflow"
                })

            # Add workflow started event - use minimum task executed_at to avoid race condition
            if state.get(b"started_at"):
                workflow_started_timestamp = state.get(b"started_at").decode()

                # Try to get minimum task execution time for more accurate started_at
                try:
                    task_ids = await run_graph.task_ids(redis, workflow_id)

                    min_task_start = None
                    for task_id in task_ids:
                        task_key = default_sharding.get_task_key(task_id, workflow_id)
                        task_executed_at = await redis.hget(task_key.encode(), b"executed_at")
                        if task_executed_at:
                            task_start_str = task_executed_at.decode()
                            try:
                                from datetime import datetime
                                task_start = datetime.fromisoformat(task_start_str)
                                if min_task_start is None or task_start < min_task_start:
                                    min_task_start = task_start
                            except:
                                pass

                    # Use minimum task start time if found
                    if min_task_start:
                        workflow_started_timestamp = min_task_start.isoformat()
                except Exception as e:
                    logger.debug(f"Could not determine workflow start from tasks: {e}")

                events.append({
                    "type": "workflow_started",
                    "timestamp": workflow_started_timestamp,
                    "data": {"workflow_id": workflow_id, "status": "running"},
                    "source": "workflow"
                })

            # Add completion/failure event
            if state.get(b"completed_at"):
                status = state.get(b"status", b"unknown").decode()
                event_type = f"workflow_{status}"
                events.append({
                    "type": event_type,
                    "timestamp": state.get(b"completed_at").decode(),
                    "data": {"workflow_id": workflow_id, "status": status},
                    "source": "workflow"
                })

    # Now get task events for all tasks in this workflow
    # The run's tasks and their names (core/run_graph.py)
    graph = await run_graph.load(redis, workflow_id)
    task_ids = set(await run_graph.task_ids(redis, workflow_id)) if graph else set()
    task_id_to_name = {t["id"]: t["name"] for t in graph.tasks if t.get("name")} if graph else {}

    # Fetch events for each task
    for task_id in task_ids:
        try:
            task_name = task_id_to_name.get(task_id, task_id)

            # Get task shard
            task_shard = default_sharding.get_shard(task_id)
            task_event_key = f"{{shard:{task_shard}}}:task:events:{task_id}"

            # Try to read task events from stream
            task_stream_data = await redis.xrevrange(
                task_event_key.encode(),
                count=50  # Limit per task
            )

            # If stream has events, use them
            if task_stream_data:
                for msg_id, data in task_stream_data:
                    try:
                        event_type = data.get(b"event_type", b"unknown").decode()
                        timestamp = data.get(b"timestamp", b"").decode()

                        # Parse event data JSON if present
                        event_data = {}
                        if b"data" in data:
                            try:
                                event_data = json.loads(data[b"data"].decode())
                            except:
                                pass

                        # Add task info to event data
                        event_data["task_id"] = task_id
                        event_data["task_name"] = task_name

                        events.append({
                            "type": event_type,
                            "timestamp": timestamp,
                            "data": event_data,
                            "message_id": msg_id.decode(),
                            "source": "task"
                        })
                    except Exception as e:
                        logger.warning(f"Error parsing task event: {e}")
                        continue
            else:
                # No stream found, create synthetic events from task state
                task_key = default_sharding.get_task_key(task_id, workflow_id)
                task_data = await redis.hgetall(task_key.encode())

                if task_data:
                    # Decode task data
                    task_state = {k.decode(): v.decode() for k, v in task_data.items()}

                    # Parse JSON fields
                    for field in ("result", "error"):
                        if field in task_state:
                            try:
                                task_state[field] = json.loads(task_state[field])
                            except json.JSONDecodeError:
                                pass

                    # Add creation event if we have created_at
                    if task_state.get("created_at"):
                        events.append({
                            "type": "task_created",
                            "timestamp": task_state.get("created_at"),
                            "data": {
                                "task_id": task_id,
                                "task_name": task_name,
                                "status": "created"
                            },
                            "source": "task"
                        })

                    # Add execution start event
                    if task_state.get("executed_at"):
                        event_data = {
                            "task_id": task_id,
                            "task_name": task_name,
                            "status": "running"
                        }
                        if task_state.get("worker_id"):
                            event_data["worker"] = task_state.get("worker_id")

                        events.append({
                            "type": "task_started",
                            "timestamp": task_state.get("executed_at"),
                            "data": event_data,
                            "source": "task"
                        })

                    # Add completion or failure event
                    if task_state.get("completed_at"):
                        status = task_state.get("status", "unknown")
                        event_type = "task_completed" if status == "completed" else f"task_{status}"
                        event_data = {
                            "task_id": task_id,
                            "task_name": task_name,
                            "status": status
                        }

                        if task_state.get("result"):
                            event_data["result"] = task_state.get("result")
                        if task_state.get("error"):
                            event_data["error"] = task_state.get("error")

                        events.append({
                            "type": event_type,
                            "timestamp": task_state.get("completed_at"),
                            "data": event_data,
                            "source": "task"
                        })

        except Exception as e:
            logger.debug(f"No events for task {task_id}: {e}")
            continue

    # Post-process: Fix workflow event timestamps to avoid race conditions
    # Workflow started should be earliest task start, workflow completed should be latest task completion
    from datetime import datetime

    task_events = [e for e in events if e.get("source") == "task"]
    workflow_events = {e.get("type"): e for e in events if e.get("source") == "workflow"}

    if task_events:
        # Find earliest task start time
        task_start_times = []
        for e in task_events:
            if "started" in e.get("type", ""):
                try:
                    task_start_times.append(datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")))
                except:
                    pass

        # Find latest task completion time
        task_completion_times = []
        for e in task_events:
            if "completed" in e.get("type", "") or "failed" in e.get("type", ""):
                try:
                    task_completion_times.append(datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")))
                except:
                    pass

        # Update workflow_started timestamp to earliest task start
        if task_start_times and "workflow_started" in workflow_events:
            min_task_start = min(task_start_times)
            workflow_events["workflow_started"]["timestamp"] = min_task_start.isoformat()

        # Update workflow completion timestamp to latest task completion
        for completion_type in ["workflow_completed", "workflow_failed", "workflow_completed_with_skips",
                                "workflow_completed_with_warnings"]:
            if task_completion_times and completion_type in workflow_events:
                max_task_completion = max(task_completion_times)
                workflow_events[completion_type]["timestamp"] = max_task_completion.isoformat()

    # Sort all events by timestamp (newest first), then by logical order for stability
    # When timestamps are equal, workflow events should come before task events
    # And within same type, follow logical sequence (submitted -> started -> completed)

    event_type_order = {
        "workflow_submitted": 0,
        "workflow_started": 1,
        "task_created": 2,
        "task_started": 3,
        "task_completed": 4,
        "task_failed": 5,
        "workflow_completed": 6,
        "workflow_failed": 6,
        "workflow_completed_with_skips": 6,
        "workflow_completed_with_warnings": 6
    }

    def sort_key(event):
        # Parse timestamp
        try:
            ts = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
        except:
            ts = datetime.min

        # Source priority: workflow (0) before task (1)
        source_priority = 0 if event.get("source") == "workflow" else 1

        # Event type priority
        type_priority = event_type_order.get(event.get("type"), 99)

        # Sort by: timestamp desc (negative for reverse), source asc, type asc
        return (-ts.timestamp(), source_priority, type_priority)

    events.sort(key=sort_key)
    events = select(events)

    # Return with no-cache headers to ensure fresh data
    from fastapi.responses import JSONResponse
    return JSONResponse(
        content={"workflow_id": workflow_id, "events": events},
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )

