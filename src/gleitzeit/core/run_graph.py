"""A run's graph - the one way to read which tasks a run has.

Which tasks, what each depends on, and the names the author gave them. Every
reader goes through this module instead of the stored definition, the
dependency-graph hash or the task index directly - so that the graph can grow
while a run runs (map, loops, tasks added by agents or people: commits on top
of the definition, docs/decisions/control-flow.md) by changing this module only.

A run's graph is its definition (v0) plus the tasks committed on top of it
while it runs (core/commits.py) - its HEAD.

Task ids are internal (UUIDs); a task's *key* is the id the author wrote
("fetch") - what messages, `inputs[...]` and `${...}` use.
"""

import json
import threading
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from .sharding import default_sharding

# task id -> workflow id, for looking a task up by id alone (API, UI)
TASK_WORKFLOW_INDEX = b"{shard:0}:index:task_workflow"


@dataclass(frozen=True)
class RunGraph:
    """A run's graph at HEAD: the definition's tasks, then the added ones."""

    workflow_id: str
    definition: Dict[str, Any]
    tasks: tuple = ()
    _by_id: Dict[str, Dict[str, Any]] = field(default_factory=dict, repr=False)
    _by_key: Dict[str, str] = field(default_factory=dict, repr=False)
    _deps: Dict[str, List[str]] = field(default_factory=dict, repr=False)
    _dependents: Dict[str, List[str]] = field(default_factory=dict, repr=False)

    @property
    def task_ids(self) -> List[str]:
        return [t["id"] for t in self.tasks]

    def task(self, task_id: str) -> Optional[Dict[str, Any]]:
        return self._by_id.get(task_id)

    def deps(self, task_id: str) -> List[str]:
        """What a task waits for at HEAD: its dependencies - for a map
        collector whose instances exist, its instances (core/mapping.py)."""
        return list(self._deps.get(task_id, []))

    @property
    def dependency_map(self) -> Dict[str, List[str]]:
        """{task id: [dependency ids]} for every task (at HEAD, see deps)."""
        return {t["id"]: list(self._deps.get(t["id"], [])) for t in self.tasks}

    def dependents(self, task_id: str) -> List[str]:
        return list(self._dependents.get(task_id, ()))

    def instances(self, collector_id: str) -> List[str]:
        """What a map / loop collector waits for, in item order ([] before it
        expanded): a map's items (for a map with a body: each item's final
        task), a loop's iteration tasks."""
        made = [t for t in self.tasks if t.get("template") == collector_id and t.get("item_final", True)]
        return [t["id"] for t in sorted(made, key=lambda t: t.get("item_index", 0))]

    def all_instances(self, collector_id: str) -> List[str]:
        """Every task a map / loop collector made - also the non-final tasks of
        map items and loop iterations (instances() has only the final ones)."""
        return [t["id"] for t in self.tasks if t.get("template") == collector_id]

    def item_tasks(self, collector_id: str, item_index: int) -> List[str]:
        """Every task of one item of a map (with a body: all of its tasks)."""
        return [t["id"] for t in self.tasks
                if t.get("template") == collector_id and t.get("item_index") == item_index]

    def key_of(self, task_id: str) -> str:
        """The id the author wrote; the internal id if there is none."""
        task = self._by_id.get(task_id) or {}
        return task.get("key") or task.get("name") or task_id

    def id_of(self, key: str) -> Optional[str]:
        """The internal id of a task by the author's id (or an internal id)."""
        return self._by_key.get(key) or (key if key in self._by_id else None)

    @property
    def keys(self) -> Dict[str, str]:
        """{author's id: internal id}."""
        return dict(self._by_key)


def from_definition(workflow_id: str, definition: Optional[Dict[str, Any]],
                    added: Optional[List[Dict[str, Any]]] = None) -> RunGraph:
    """A run's graph from its stored definition (also an archived manifest's)
    and the tasks added after it (in commit order)."""
    definition = definition or {}
    tasks = tuple(t for t in list(definition.get("tasks", [])) + list(added or []) if t.get("id"))
    deps = {t["id"]: list(t.get("dependencies") or []) for t in tasks}
    made: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        if t.get("template") and t.get("item_final", True):      # a map item's final task
            made.setdefault(t["template"], []).append(t)
    for collector, instances in made.items():          # a collector waits for its instances
        if collector in deps:
            deps[collector] = [t["id"] for t in sorted(instances, key=lambda t: t.get("item_index", 0))]
    dependents: Dict[str, List[str]] = {}
    for t in tasks:                                     # in task order, as before
        for d in dict.fromkeys(deps.get(t["id"], ())):  # a dependency listed twice counts once
            dependents.setdefault(d, []).append(t["id"])
    return RunGraph(
        workflow_id=workflow_id,
        definition=definition,
        tasks=tasks,
        _by_id={t["id"]: t for t in tasks},
        _by_key={t["key"]: t["id"] for t in tasks if t.get("key")},
        _deps=deps,
        _dependents=dependents,
    )


# Parsed graphs, per reader and run, valid while the run's HEAD is unchanged: a
# graph only changes by a commit, and every commit moves HEAD. Reading the
# definition and every added task and parsing them on each call made the
# DependencyWorker O(N) per task completion - O(N^2) for a map of N items - and
# evidence records O(N^2) per seal. Kept per reader (the Redis client, a
# manifest's read-only view): a reader's copies never answer another reader -
# an archived snapshot is never read from the live store's copy, or one
# snapshot from another's with the same run and HEAD - also when two readers
# compare equal: copies are kept by the reader's identity, not its value. An
# entry leaves with its reader (weakref.finalize, before its id can be reused);
# a reader that cannot be referenced weakly keeps none. Callers must not modify what they get (they
# copy before changing a task).
# Finishing a run reads its manifest in a worker thread (core/evidence.py), so the
# table of readers is used from more than one thread: under _LOCK (re-entrant: a
# reader's finalizer can run during garbage collection in a thread holding it). A
# reader's own copies are used by the thread that uses the reader.
_CACHES: "Dict[int, OrderedDict[str, tuple]]" = {}
_CACHE_SIZE = 128
_LOCK = threading.RLock()


def _forget(key: int) -> None:
    with _LOCK:
        _CACHES.pop(key, None)


def _copies(reader) -> "Optional[OrderedDict[str, tuple]]":
    key = id(reader)
    with _LOCK:
        copies = _CACHES.get(key)
        if copies is not None:
            return copies
        try:
            weakref.finalize(reader, _forget, key)
        except TypeError:
            return None
        copies = _CACHES[key] = OrderedDict()
        return copies


async def load(redis, workflow_id: str, cached: bool = True) -> Optional[RunGraph]:
    """The run's graph at HEAD; None if the run is not in Redis. `cached=False`:
    read and parsed now - evidence checks what is stored, never a copy kept
    from earlier (a definition changed under an unchanged HEAD verified from a
    warm cache: audit 0.5.6, V1); what it read becomes this reader's copy."""
    from . import commits
    head = await redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"graph_head")
    copies = _copies(redis) if head else None   # runs without a history (before 0.1.0): not kept
    if copies is not None and cached:
        hit = copies.get(workflow_id)
        if hit and hit[0] == head:
            copies.move_to_end(workflow_id)
            return hit[1]
    raw = await redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(), b"workflow")
    if not raw:
        return None
    try:
        graph = from_definition(workflow_id, json.loads(raw), await commits.added_tasks(redis, workflow_id))
    except (ValueError, TypeError):
        return None
    if copies is not None:
        copies[workflow_id] = (head, graph)
        copies.move_to_end(workflow_id)
        while len(copies) > _CACHE_SIZE:
            copies.popitem(last=False)
    return graph


async def task(redis, workflow_id: str, task_id: str) -> Optional[Dict[str, Any]]:
    graph = await load(redis, workflow_id)
    return graph.task(task_id) if graph else None


async def task_keys(redis, workflow_id: str) -> Dict[str, str]:
    """{author's id: internal id} for a run."""
    graph = await load(redis, workflow_id)
    return graph.keys if graph else {}


# ---------------------------------------------------------------- the per-run task index

def _tasks_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("tasks", workflow_id).encode()


async def index_tasks(redis, workflow_id: str, task_ids: Iterable[str]) -> None:
    """Record tasks as belonging to the run: the per-run task set and the
    task -> workflow lookup. The loader calls it for the definition, the API
    for tasks it adds (the commit writes the per-run set itself, atomically;
    the lookup lives in another hash slot). (The per-run set used to be read
    but never written.)"""
    ids = [t for t in task_ids if t]
    if not ids:
        return
    async with redis.pipeline(transaction=False) as pipe:
        pipe.sadd(_tasks_key(workflow_id), *[t.encode() for t in ids])
        pipe.hset(TASK_WORKFLOW_INDEX, mapping={t.encode(): workflow_id.encode() for t in ids})
        await pipe.execute()


async def task_ids(redis, workflow_id: str) -> List[str]:
    """All task ids of a run - from the per-run index, else from the graph
    (runs indexed before the index was written)."""
    members = await redis.smembers(_tasks_key(workflow_id))
    if members:
        return sorted(m.decode() if isinstance(m, bytes) else m for m in members)
    graph = await load(redis, workflow_id)
    return graph.task_ids if graph else []


async def workflow_of(redis, task_id: str) -> Optional[str]:
    raw = await redis.hget(TASK_WORKFLOW_INDEX, task_id.encode())
    return raw.decode() if raw else None


# ---------------------------------------------------------------- the dependency index

def _dependency_index_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("dependency:graph", workflow_id).encode()


async def write_dependency_index(redis, workflow_id: str, dependency_map: Dict[str, List[str]]) -> None:
    """The derived {task id: [dependency ids]} hash - read on every completion,
    so it is kept as an index next to the definition; rebuildable from it."""
    if dependency_map:
        await redis.hset(_dependency_index_key(workflow_id),
                         mapping={t.encode(): json.dumps(d).encode() for t, d in dependency_map.items()})


async def dependency_map(redis, workflow_id: str) -> Dict[str, List[str]]:
    """{task id: [dependency ids]} from the index; from the graph if the index
    is missing (it is derived)."""
    raw = await redis.hgetall(_dependency_index_key(workflow_id))
    if raw:
        return {(k.decode() if isinstance(k, bytes) else k): json.loads(v) for k, v in raw.items()}
    graph = await load(redis, workflow_id)
    return graph.dependency_map if graph else {}
