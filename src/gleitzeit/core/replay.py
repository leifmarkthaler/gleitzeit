"""
Replaying workflows: a replay is a NEW run linked to the original, which is never
changed (debugging compares runs; auditing needs the original intact).

A workflow replay re-runs everything from a task onwards (or everything), with the
original definition or a corrected one. Tasks that need not run again take their
result from the original run ("reused"):

- rerun = the task given as `from_task`, every task whose definition changed or is
  new, every validation task (cheap; re-evaluating keeps skip/block decisions
  right), every task that did not complete in the original - and everything
  downstream of any of these;
- every other task is reused. Without `from_task` and without changes, everything
  runs again.

The plan is stored for the new run in `workflow:replay:<new id>`; the
DependencyWorker applies it when the run starts. The original lists its replays in
`workflow:replays:<id>` (sorted set by time).
"""

import json
from typing import Any, Dict, List, Optional, Set

from .sharding import default_sharding

from .statuses import WORKFLOW_FINAL as FINISHED  # noqa: E402 (the one list)


def submittable(stored: Dict[str, Any]) -> Dict[str, Any]:
    """The stored (loaded) definition in submittable form: the author's task ids."""
    key_of = {t["id"]: t.get("key") or t["id"] for t in stored.get("tasks", [])}

    def author_form(t: Dict[str, Any]) -> Dict[str, Any]:
        """A stored task as written: its name, depends_on by name - no internal ids."""
        task = {k: v for k, v in t.items() if k not in ("id", "key", "workflow_id", "dependencies", "name", "origin")}
        task["name"] = t.get("key") or t.get("name") or t["id"]
        task["depends_on"] = [key_of.get(d, d) for d in t.get("dependencies", [])]
        if isinstance(task.get("tasks"), list) and "map" in task:
            # a map's body, stored in loaded form too
            task["tasks"] = [author_form(b) for b in task["tasks"]]
            task.pop("type", None)
        if isinstance(task.get("loop"), dict):
            # the loop body is stored transformed too (its own dependencies stay
            # local names; those on outer tasks are ids)
            spec = {k: v for k, v in task["loop"].items() if k != "start_task"}
            spec["tasks"] = [author_form(b) for b in spec.get("tasks") or []]
            task["loop"] = spec
            task.pop("type", None)                    # the loader marks loop tasks itself
        return task

    tasks = [author_form(t) for t in stored.get("tasks", [])]
    return {k: v for k, v in stored.items() if k not in ("id", "tasks", "created_at")} | {"tasks": tasks}


def _signature(task: Dict[str, Any], key_of: Dict[str, str]) -> str:
    """What makes a task's work the same: protocol, method, params, dependencies -
    and for a map or loop what it runs: its list, limits, join rule and the
    tasks of its body (by name; their ids differ per run). It used to leave the
    body out: a corrected map body counted as unchanged - nothing changed, so
    everything ran again; or, with another change in the same replay, the map's
    old results were reused."""
    return json.dumps(_shape(task, key_of), sort_keys=True, default=str)


def work_shape(task: Dict[str, Any], key_of: Dict[str, str]) -> Dict[str, Any]:
    """A task's work identity, as the plan compares it (`_signature`): protocol, method, params,
    dependencies by key, its execution settings (map, max_items, join, optional, cancel_remaining,
    replay) and any map or loop body - never its run-specific id. Also the identity the check of
    earlier decisions' playback compares (core/decision_contract)."""
    return _shape(task, key_of)


def _shape(task: Dict[str, Any], key_of: Dict[str, str]) -> Dict[str, Any]:
    shape = {
        "protocol": task.get("protocol"), "method": task.get("method"), "params": task.get("params"),
        "depends_on": sorted(key_of.get(d, d) for d in task.get("dependencies", [])),
    }
    for field in ("map", "max_items", "join", "optional", "cancel_remaining", "replay"):
        if task.get(field) is not None:
            shape[field] = task[field]
    if isinstance(task.get("tasks"), list):                      # a map's body
        shape["body"] = _body(task["tasks"], key_of)
    loop = task.get("loop")
    if isinstance(loop, dict):
        spec = {k: v for k, v in loop.items() if k not in ("tasks", "start_task")}
        if loop.get("start_task"):
            spec["start_task"] = key_of.get(loop["start_task"], loop["start_task"])
        spec["body"] = _body(loop.get("tasks") or [], key_of)
        shape["loop"] = spec
    return shape


def _body(tasks: List[Dict[str, Any]], key_of: Dict[str, str]) -> Dict[str, Any]:
    """A body's tasks by name - their dependencies on each other are local
    names; one on a task outside the body (`files: ["sources/..."]`) is that
    task's id, new with every load - by its name too (else the map counted as
    changed in every replay, its items all ran again)."""
    return {b.get("key") or b.get("name") or b.get("id"): _shape(b, key_of) for b in tasks}


def always_runs(task: Dict[str, Any]) -> bool:
    """`replay: always` - the task runs in every replay (its output depends on
    something outside its recorded input)."""
    return task.get("replay") == "always"


def plan(original: Dict[str, Any], new: Dict[str, Any], completed: Set[str],
         from_task: Optional[str] = None) -> Dict[str, Any]:
    """Which tasks of `new` (loaded form) run, which reuse `original`'s results
    and which are decided by their input when they are ready
    (docs/decisions/replay.md, section 3).

    completed: keys of the tasks that completed in the original run.
    Returns {"rerun": [keys], "reuse": {key: original task id}, "check": [keys],
             "changed": [...], "added": [...], "removed": [...]}:
    - rerun: `from_task` and everything downstream of it (forced); changed and
      new tasks, tasks that did not complete, validations, `replay: always`;
      with no change and no from_task (a plain replay): everything;
    - check: downstream of a rerun task, not through from_task - reused at
      run time if the original completed with the same definition and the
      same recorded input (core/fingerprint.py), else run;
    - reuse: the rest - the original's result at once (if it can be read).
    """
    o_key = {t["id"]: t.get("key", t["id"]) for t in original.get("tasks", [])}
    n_key = {t["id"]: t.get("key", t["id"]) for t in new.get("tasks", [])}
    o_tasks = {o_key[t["id"]]: t for t in original.get("tasks", [])}
    n_tasks = {n_key[t["id"]]: t for t in new.get("tasks", [])}

    if from_task is not None and from_task not in n_tasks:
        raise ValueError(f"Task '{from_task}' is not in the workflow")

    added = sorted(set(n_tasks) - set(o_tasks))
    removed = sorted(set(o_tasks) - set(n_tasks))
    changed = sorted(k for k in set(n_tasks) & set(o_tasks)
                     if _signature(n_tasks[k], n_key) != _signature(o_tasks[k], o_key))

    children: Dict[str, List[str]] = {k: [] for k in n_tasks}
    for k, t in n_tasks.items():
        for d in t.get("dependencies", []):
            children.setdefault(n_key.get(d, d), []).append(k)

    def downstream(roots) -> Set[str]:
        out, stack = set(), list(roots)
        while stack:
            k = stack.pop()
            if k not in out:
                out.add(k)
                stack.extend(children.get(k, []))
        return out

    if from_task is None and not added and not changed:
        forced = set(n_tasks)                       # plain replay: run everything again
    else:
        forced = downstream([from_task]) if from_task else set()
    local = set(added) | set(changed) | {
        k for k, t in n_tasks.items()
        if k not in completed or str(t.get("protocol", "")).startswith("validation/") or always_runs(t)}
    rerun = forced | local
    check = downstream(local) - rerun

    return {
        "rerun": sorted(rerun),
        "reuse": {k: o_tasks[k]["id"] for k in sorted(set(n_tasks) - rerun - check)},
        "check": sorted(check),
        "forced": sorted(forced),
        "changed": changed, "added": added, "removed": removed,
    }


# instance outcomes that leave a map / loop with a gap - not the decisions of a
# validation (skipped, blocked): those are what the run was meant to do
GAPS = {"failed", "cancelled"}


def with_gaps(tasks: List[Dict[str, Any]], status_of: Dict[str, Optional[str]]) -> Set[str]:
    """The keys of the maps and loops of a run that completed with a gap - an
    instance failed or was cancelled (a tolerant join, `all_done`, completes
    with None for it). A replay runs them again instead of reusing their
    result: with instance reuse only the gaps run.

    tasks: the run graph's tasks (with `template`, the collector an instance
    belongs to - nested maps chain upwards); status_of: task id -> status."""
    by_id = {t["id"]: t for t in tasks}
    out: Set[str] = set()
    for t in tasks:
        if status_of.get(t["id"]) not in GAPS:
            continue
        parent = t.get("template")
        while parent and parent in by_id:
            out.add(by_id[parent].get("key") or parent)
            parent = by_id[parent].get("template")
    return out


def plan_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("replay", workflow_id).encode()


def replays_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("replays", workflow_id).encode()


async def missing_evidence(redis, result: Any, file_records: Any = None) -> Optional[str]:
    """Why an original's result cannot be reused (design section 3, "Evidence
    for every reuse"): a large value (blob) that is neither in Redis nor in the
    archive, or a file whose content is not in the store. None: it can be read.
    A missing blob must never become a completed reused task."""
    from .archive import blob_object, get_archive
    from .blobs import blob_key, is_ref
    from . import files as run_files
    refs = []

    def walk(v):
        if is_ref(v):
            refs.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(result)
    archive = None
    for ref in refs:
        if await redis.exists(blob_key(ref["run"], ref["$blob"])):
            continue
        archive = archive or get_archive()
        if archive is None or not await archive.store.exists(blob_object(ref["$blob"])):
            return f"value {ref['$blob'][:19]} is not available"
    try:
        records = json.loads(file_records) if isinstance(file_records, (str, bytes)) else (file_records or [])
    except ValueError:
        return "its file records cannot be read"
    for record in records or []:
        if record.get("stored") is False or not record.get("sha256"):
            continue                                   # never stored (too large): reused as recorded
        if not await run_files.store().exists(run_files.object_key(record["sha256"])):
            return f"file {record.get('name')} is not available"
    return None
