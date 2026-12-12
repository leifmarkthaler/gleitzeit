"""A run's graph as an append-only history of commits (docs/decisions/control-flow.md).

- **v0** is the definition as submitted: a commit with the definition object
  and one node object per task.
- Every change while the run runs is a commit on top that only **adds nodes**
  (tasks added through the API now; map expansions and loop iterations later).
  It records its parent, its nodes and its cause.
- The run's graph = v0 + all commits (HEAD).

Commits describe what should run; execution (status, attempts, results)
stays attached to task ids and is never part of a hash.

Storage, per run, in Redis (one hash slot - one atomic script):
- `graph:objects`  {address: canonical JSON} - definition, nodes, commits
- `graph:commits`  the commit addresses, in order (index = version)
- `graph:nodes`    the materialised index of nodes added after v0
                   ({task id: {"v": version, "pos": i, "task": {...}}}) -
                   derived, rebuildable from the commits; v0's tasks are the
                   stored definition (`data.workflow`)
- run state `graph_head` / `graph_version`

`commit_nodes` is atomic and conflict-safe: it applies only if HEAD is still
the expected parent and the run is in an allowed status; in the same step the
nodes join the dependency index, the per-run task index and the counters -
they exist and are counted before any of them can run.
"""

import json
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import objects
from .sharding import default_sharding
from .run_guard import RUN_CLOSED, TYPED

# statuses a run may receive new nodes in (not before the DependencyWorker
# started it, not after it finished)
ADDABLE_STATUSES = ("running", "waiting", "scheduled")

def _positive_int_env(name: str, default: int) -> int:
    """A limit from the environment - a whole number of at least 1, else the default
    (a bad value is reported, not silently used)."""
    import logging
    import os
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
        if value >= 1:
            return value
    except ValueError:
        pass
    logging.getLogger(__name__).warning(f"{name}={raw!r} is not a whole number >= 1 - using {default}")
    return default


# graph versions per run (each loop iteration, map expansion, added tasks is one) -
# a guard against unbounded growth; raise it deliberately (the server's setting decides)
MAX_COMMITS = _positive_int_env("GLEITZEIT_MAX_COMMITS_PER_RUN", 200)

# fields the API puts into a submitted definition that belong to the run, not
# to the definition - left out, so the same definition has the same address
RUN_FIELDS = ("workflow_id",)


def _key(kind: str, workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key(kind, workflow_id).encode()


def objects_key(workflow_id: str) -> bytes:
    return _key("graph:objects", workflow_id)


def commits_key(workflow_id: str) -> bytes:
    return _key("graph:commits", workflow_id)


def nodes_key(workflow_id: str) -> bytes:
    return _key("graph:nodes", workflow_id)


KEY_KINDS = ("graph:objects", "graph:commits", "graph:nodes")

# The backup outbox: the commit script adds an entry in the same step (a
# commit cannot exist without it); the ArchiveWorker copies the commit's
# objects and the run's ref to the archive store and acknowledges after.
OUTBOX = "objects:outbox"
OUTBOX_GROUP = "archive-backup"


def outbox_key(workflow_id: str) -> bytes:
    return f"{{shard:{default_sharding.get_shard(workflow_id)}}}:{OUTBOX}".encode()


_backup: Optional[bool] = None


def backup_enabled() -> bool:
    """Commits are backed up when there is an archive to back them up to
    (otherwise the outbox would only grow)."""
    global _backup
    if _backup is None:
        from .archive import archive_settings
        _backup = bool(archive_settings().get("enabled"))
    return _backup


class CommitConflict(Exception):
    """HEAD moved (another commit came first): re-read and try again."""


class NotAddable(Exception):
    """The run is not in a status that accepts new nodes."""

    def __init__(self, status: str):
        self.status = status
        super().__init__(f"Workflow is {status or 'not started'} - tasks can only be added to a "
                         f"{' / '.join(ADDABLE_STATUSES)} workflow")


# KEYS: state, commits, objects, nodes, dependency index, task set, outbox
# ARGV: parent, commit address, allowed statuses (csv, '' = any), count (1/0),
#       n objects, backup (1/0), workflow id,
#       (address, json) * n, m nodes, (task id, deps json, index json) * m,
#       k index updates, (task id, deps json) * k   (a map collector -> its instances)
_COMMIT_LUA = RUN_CLOSED + TYPED + """
local closed = run_closed(KEYS[1])                -- gone or archived: no commit (it would recreate the state)
if closed then return {-1, closed} end
local bad = typed(KEYS[2], 'list', KEYS[3], 'hash', KEYS[4], 'hash', KEYS[5], 'hash', KEYS[6], 'set',
                  KEYS[7], 'stream')
if bad then return bad end
local head = redis.call('HGET', KEYS[1], 'graph_head') or ''
if head ~= ARGV[1] then return {0, head} end
if ARGV[3] ~= '' then
  local status = redis.call('HGET', KEYS[1], 'status') or ''
  local ok = false
  for s in string.gmatch(ARGV[3], '[^,]+') do if s == status then ok = true end end
  if not ok then return {-1, status} end
end
local n = tonumber(ARGV[5])
local i = 8
for _ = 1, n do
  redis.call('HSETNX', KEYS[3], ARGV[i], ARGV[i + 1])
  i = i + 2
end
local m = tonumber(ARGV[i])
i = i + 1
local seq = redis.call('RPUSH', KEYS[2], ARGV[2]) - 1
for _ = 1, m do
  if ARGV[4] == '1' then
    redis.call('HSET', KEYS[4], ARGV[i], ARGV[i + 2])
    redis.call('HSET', KEYS[5], ARGV[i], ARGV[i + 1])
    redis.call('SADD', KEYS[6], ARGV[i])
  end
  i = i + 3
end
if ARGV[4] == '1' and m > 0 then
  redis.call('HINCRBY', KEYS[1], 'total_tasks', m)
  redis.call('HINCRBY', KEYS[1], 'pending_tasks', m)
end
local k = tonumber(ARGV[i] or '0')
i = i + 1
for _ = 1, k do
  redis.call('HSET', KEYS[5], ARGV[i], ARGV[i + 1])
  i = i + 2
end
redis.call('HSET', KEYS[1], 'graph_head', ARGV[2], 'graph_version', seq)
if ARGV[6] == '1' then
  redis.call('XADD', KEYS[7], '*', 'workflow_id', ARGV[7], 'commit', ARGV[2], 'version', seq)
end
return {1, seq}
"""


def _node(task: Dict[str, Any]) -> Dict[str, Any]:
    """A node object: the task as it will run (its spec), nothing about execution."""
    return {k: v for k, v in task.items() if not k.startswith("_")}


def node_address(task: Dict[str, Any]) -> str:
    return objects.address(_node(task))


async def _apply(redis, workflow_id: str, parent: str, commit: Dict[str, Any],
                 extra_objects: List[Tuple[str, Any]], tasks: List[Dict[str, Any]],
                 allowed: Iterable[str], count: bool,
                 index_updates: Optional[Dict[str, List[str]]] = None) -> Tuple[str, int]:
    commit_addr = objects.address(commit)
    objs = list(extra_objects) + [(objects.address(_node(t)), _node(t)) for t in tasks] + [(commit_addr, commit)]
    args: List[Any] = [parent, commit_addr, ",".join(allowed), "1" if count else "0", len(objs),
                       "1" if backup_enabled() else "0", workflow_id]
    for addr, value in objs:
        args += [addr, objects.canonical(value)]
    args.append(len(tasks))
    version = commit["version"]
    for pos, t in enumerate(tasks):
        args += [t["id"], json.dumps(list(t.get("dependencies") or [])),
                 json.dumps({"v": version, "pos": pos, "task": _node(t)})]
    args.append(len(index_updates or {}))
    for task_id, deps in (index_updates or {}).items():
        args += [task_id, json.dumps(deps)]
    keys = [_key("state", workflow_id), commits_key(workflow_id), objects_key(workflow_id),
            nodes_key(workflow_id), _key("dependency:graph", workflow_id), _key("tasks", workflow_id),
            outbox_key(workflow_id)]
    ok, value = await redis.eval(_COMMIT_LUA, len(keys), *keys, *args)
    value = value.decode() if isinstance(value, bytes) else value
    if ok == 0:
        raise CommitConflict(f"HEAD is {value or 'empty'}, expected {parent or 'empty'}")
    if ok == -1:
        raise NotAddable(value)
    return commit_addr, int(value)


async def head(redis, workflow_id: str) -> Tuple[str, int]:
    """(HEAD commit address, version); ('', -1) if the run has no commits."""
    raw = await redis.hmget(_key("state", workflow_id), [b"graph_head", b"graph_version"])
    if not raw[0]:
        return "", -1
    return raw[0].decode(), int(raw[1] or 0)


async def commit_definition(redis, workflow_id: str, definition: Dict[str, Any],
                            tasks: List[Dict[str, Any]], author: Optional[str] = None) -> str:
    """v0: the definition as submitted and its tasks (the loader, once per run).
    Idempotent: a redelivered load finds v0 there and leaves it."""
    current, _ = await head(redis, workflow_id)
    if current:
        return current
    definition = {k: v for k, v in (definition or {}).items() if k not in RUN_FIELDS}
    commit = {"version": 0, "parent": None, "definition": objects.address(definition),
              "nodes": [objects.address(_node(t)) for t in tasks],
              "cause": {"kind": "submitted", **({"author": author} if author else {})},
              "time": datetime.utcnow().isoformat()}
    try:
        addr, _ = await _apply(redis, workflow_id, "", commit, [(commit["definition"], definition)],
                               tasks, allowed=(), count=False)
    except CommitConflict:                       # a concurrent load wrote it
        addr, _ = await head(redis, workflow_id)
    return addr


async def ensure_definition_commit(redis, workflow_id: str) -> str:
    """v0 for a run loaded before commits existed (from its stored definition)."""
    current, _ = await head(redis, workflow_id)
    if current:
        return current
    raw = await redis.hget(_key("data", workflow_id), b"workflow")
    definition = json.loads(raw) if raw else {}
    return await commit_definition(redis, workflow_id, definition, list(definition.get("tasks") or []))


async def commit_nodes(redis, workflow_id: str, parent: str, tasks: List[Dict[str, Any]],
                       cause: Dict[str, Any], allowed: Iterable[str] = ADDABLE_STATUSES,
                       index_updates: Optional[Dict[str, List[str]]] = None) -> Tuple[str, int]:
    """Add `tasks` (validated, internal ids, dependencies on existing tasks) as
    one commit on top of `parent`. Returns (commit address, version).
    `index_updates`: dependency-index entries of existing tasks to rewrite in
    the same step - only what run_graph derives anyway (a map collector waits
    for its instances); node objects are never changed.
    Raises CommitConflict if HEAD moved, NotAddable if the run's status does not
    allow it."""
    if not tasks:
        raise ValueError("a commit adds at least one task")
    _, version = await head(redis, workflow_id)
    if version + 1 >= MAX_COMMITS:
        raise ValueError(f"the workflow has {version + 1} versions already (limit {MAX_COMMITS})")
    commit = {"version": version + 1, "parent": parent,
              "nodes": [objects.address(_node(t)) for t in tasks],
              "cause": cause, "time": datetime.utcnow().isoformat()}
    return await _apply(redis, workflow_id, parent, commit, [], tasks, allowed=allowed, count=True,
                        index_updates=index_updates)


# ---------------------------------------------------------------- reading

async def added_entries(redis, workflow_id: str) -> List[Dict[str, Any]]:
    """The tasks committed after v0 as {"v": version, "pos": i, "task": {...}},
    in commit order (the materialised index)."""
    raw = await redis.hgetall(nodes_key(workflow_id))
    if not raw:
        return []
    entries = [json.loads(v) for v in raw.values()]
    entries.sort(key=lambda e: (e["v"], e["pos"]))
    return entries


async def added_tasks(redis, workflow_id: str) -> List[Dict[str, Any]]:
    """The tasks committed after v0, in commit order."""
    return [e["task"] for e in await added_entries(redis, workflow_id)]


async def graph_at(redis, workflow_id: str, version: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """The run's graph at `version` (HEAD if None): {"version", "commit",
    "tasks": [task with "version" - the version that added it]}; None if the
    run or the version does not exist."""
    raw = await redis.hget(_key("data", workflow_id), b"workflow")
    if not raw:
        return None
    addrs = [a.decode() for a in await redis.lrange(commits_key(workflow_id), 0, -1)]
    head_version = len(addrs) - 1
    version = head_version if version is None else version
    if version < 0 or (addrs and version > head_version):
        return None
    tasks = [{**t, "version": 0} for t in json.loads(raw).get("tasks", [])]
    tasks += [{**e["task"], "version": e["v"]} for e in await added_entries(redis, workflow_id) if e["v"] <= version]
    return {"version": version, "commit": addrs[version] if addrs else None, "tasks": tasks}


async def get_object(redis, workflow_id: str, addr: str) -> Optional[Dict[str, Any]]:
    raw = await redis.hget(objects_key(workflow_id), addr.encode())
    return json.loads(raw) if raw else None


async def history(redis, workflow_id: str) -> List[Dict[str, Any]]:
    """The run's commits, oldest first: {address, version, parent, cause, time, nodes}."""
    addrs = [a.decode() for a in await redis.lrange(commits_key(workflow_id), 0, -1)]
    if not addrs:
        return []
    raw = await redis.hmget(objects_key(workflow_id), [a.encode() for a in addrs])
    out = []
    for addr, data in zip(addrs, raw):
        commit = json.loads(data) if data else {}
        out.append({"address": addr, **commit})
    return out


async def verify_chain(redis, workflow_id: str) -> List[str]:
    """Problems found re-hashing the run's history (empty: intact): every
    object matches its address, every commit's parent is the one before it,
    every node and the definition are present."""
    problems = []
    addrs = [a.decode() for a in await redis.lrange(commits_key(workflow_id), 0, -1)]
    stored = {k.decode(): v for k, v in (await redis.hgetall(objects_key(workflow_id))).items()}
    previous = None
    for version, addr in enumerate(addrs):
        data = stored.get(addr)
        if data is None or not objects.verify(addr, data):
            problems.append(f"v{version}: commit {addr} missing or altered")
            previous = addr
            continue
        commit = json.loads(data)
        if commit.get("parent") != previous or commit.get("version") != version:
            problems.append(f"v{version}: parent/version do not chain")
        for ref in commit.get("nodes", []) + ([commit["definition"]] if commit.get("definition") else []):
            if ref not in stored or not objects.verify(ref, stored[ref]):
                problems.append(f"v{version}: object {ref} missing or altered")
        previous = addr
    head_addr, _ = await head(redis, workflow_id)
    if addrs and head_addr != addrs[-1]:
        problems.append(f"HEAD {head_addr} is not the last commit {addrs[-1]}")
    return problems


async def backup_lag(redis) -> Dict[str, Any]:
    """Commits not backed up yet (all shards) and the age of the oldest - a
    stuck backup shows here (/system/metrics)."""
    import time
    waiting, oldest_ms = 0, None
    for shard in range(default_sharding.num_shards):
        key = f"{{shard:{shard}}}:{OUTBOX}".encode()
        if not await redis.exists(key):
            continue
        groups = {(g["name"].decode() if isinstance(g["name"], bytes) else g["name"]): g
                  for g in await redis.xinfo_groups(key)}
        group = groups.get(OUTBOX_GROUP)
        if group is None:                                  # no backup consumer yet: everything waits
            entries = await redis.xrange(key, count=1)
            waiting += await redis.xlen(key)
            first = entries[0][0] if entries else None
        else:
            waiting += int(group.get("pending") or 0) + int(group.get("lag") or 0)
            pending = await redis.xpending(key, OUTBOX_GROUP)
            first = pending.get("min") if pending and pending.get("pending") else None
            if first is None and group.get("lag"):
                last = group.get("last-delivered-id") or b"0-0"
                last = last.decode() if isinstance(last, bytes) else last
                entries = await redis.xrange(key, min=f"({last}", count=1)
                first = entries[0][0] if entries else None
        if first:
            ms = int((first.decode() if isinstance(first, bytes) else first).split("-")[0])
            oldest_ms = ms if oldest_ms is None else min(oldest_ms, ms)
    age = round(time.time() - oldest_ms / 1000, 1) if oldest_ms else 0
    return {"enabled": backup_enabled(), "waiting": waiting, "oldest_seconds": age}
