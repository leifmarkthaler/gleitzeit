"""
Listing runs - live ones in Redis and archived ones - newest first, without
reading every run.

- `{shard:N}:workflows:by_time`   live runs (sorted set, score = submission time),
  written by the loader, removed when a run is archived or deleted
- `{shard:N}:archive:runs`        archived runs (same, score = submission time)
- `{shard:N}:archive:summaries`   per archived run a small JSON summary: name,
  status, times, task counts and per task id/key/type/status (what lists show)
- `{shard:0}:archive:counts`      archived runs and tasks per status (metrics)
- `{shard:N}:archive:listed`      archived runs that have a summary (score =
  archive time) and `{shard:N}:archive:task_summaries` those whose summary
  still lists its tasks: the per-task part is dropped after
  `archive.keep_task_summaries_days` (30) - lists then read the tasks from
  the archive -, the summary after `archive.keep_run_summaries_days` (365) -
  the run is no longer listed, still readable by id. Redis stays bounded.

A page is built by taking the newest offset+limit entries of each shard's two
sorted sets, merging them and reading details only for that page.
"""

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .sharding import default_sharding
from . import run_checks, run_graph
from .run_times import run_times

ARCHIVE_COUNTS = b"{shard:0}:archive:counts"


def live_index_key(shard: int) -> bytes:
    return f"{{shard:{shard}}}:workflows:by_time".encode()


def archived_index_key(shard: int) -> bytes:
    return f"{{shard:{shard}}}:archive:runs".encode()


def summaries_key(shard: int) -> bytes:
    return f"{{shard:{shard}}}:archive:summaries".encode()


def listed_key(shard: int) -> bytes:
    return f"{{shard:{shard}}}:archive:listed".encode()


def task_summaries_key(shard: int) -> bytes:
    return f"{{shard:{shard}}}:archive:task_summaries".encode()


BACKFILLED = b"{shard:0}:archive:backfilled"


def utc_timestamp(value) -> Optional[float]:
    """Server timestamps are naive UTC ISO strings."""
    if not value:
        return None
    text = value.decode() if isinstance(value, bytes) else str(value)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _t(v) -> str:
    return v.decode() if isinstance(v, bytes) else ("" if v is None else str(v))


# --------------------------------------------------------------------------- writing

async def index_live(redis, workflow_id: str, submitted_at=None) -> None:
    """List a live run - only one that exists (core/run_guard.py)."""
    from . import run_guard
    shard = default_sharding.get_shard(workflow_id)
    score = utc_timestamp(submitted_at) or datetime.now(timezone.utc).timestamp()
    await run_guard.write(redis, workflow_id, [("ZADD", live_index_key(shard), "NX", repr(float(score)), workflow_id)])


async def unindex_live(redis, workflow_id: str) -> None:
    await redis.zrem(live_index_key(default_sharding.get_shard(workflow_id)), workflow_id.encode())


def labels_in(state: Dict[str, Any]) -> List[str]:
    """A run's labels from its state (JSON text) - [] when there are none."""
    try:
        labels = json.loads(state.get("labels") or "[]")
    except (TypeError, ValueError):
        return []
    return [l for l in labels if isinstance(l, str)] if isinstance(labels, list) else []


def summary_of(manifest: Dict[str, Any]) -> Dict[str, Any]:
    state = manifest.get("state") or {}
    from .agents import summary_fields
    defined = {t.get("id"): t for t in (manifest.get("definition") or {}).get("tasks", [])}
    for entry in (manifest.get("graph") or {}).get("added") or []:            # tasks added while it ran
        task = entry.get("task") or {}
        defined.setdefault(task.get("id"), task)
    protocol = {tid: t.get("protocol", "") for tid, t in defined.items()}
    return {
        "workflow_id": manifest["workflow_id"],
        "name": manifest.get("name") or state.get("name") or "",
        "status": manifest.get("status") or state.get("status") or "unknown",
        "submitted_at": manifest.get("submitted_at") or state.get("submitted_at") or "",
        "completed_at": manifest.get("completed_at") or "",
        **run_times({**state, "submitted_at": manifest.get("submitted_at") or state.get("submitted_at")}),
        "archived_at": manifest.get("archived_at") or "",
        "replay_of": (manifest.get("lineage") or {}).get("replay_of") or "",
        "labels": labels_in(state),
        "checks": run_checks.stored(state),
        "task_count": len(manifest.get("tasks", [])),
        "tasks": [{"task_id": t["task_id"], "key": t.get("key", t["task_id"]),
                   "type": (protocol.get(t["task_id"]) or "").split("/")[0],
                   "status": (t.get("state") or {}).get("status", ""),
                   "completed_at": (t.get("state") or {}).get("completed_at", ""),
                   "executed_at": (t.get("state") or {}).get("executed_at", ""),
                   **_files_field(t.get("state") or {}),                        # the files page, once archived
                   **summary_fields(defined.get(t["task_id"]) or {}),           # agents found once archived
                   **_tokens_field(t.get("state") or {})}                       # and their tokens
                  for t in manifest.get("tasks", [])],
    }


def _tokens_field(state: Dict[str, Any]) -> Dict[str, Any]:
    """A model task's token counts, kept in the archive summary - the Agents
    list showed them for live runs (from the result) and lost them once a run
    was archived."""
    from .agents import _tokens
    result = state.get("result")
    if isinstance(result, dict) and "$blob" not in result:
        tokens = _tokens(result)
        if tokens:
            return {"tokens": tokens}
    return {}


def _files_field(state: Dict[str, Any]) -> Dict[str, Any]:
    from . import files as run_files
    records = run_files.records_of(state)
    return {"files": records} if records else {}


def task_counts(tasks: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """{"status": {status: n}, "type": {type: n}} of a summary's tasks."""
    out: Dict[str, Dict[str, int]] = {"status": {}, "type": {}}
    for t in tasks:
        for kind, value in (("status", t.get("status")), ("type", t.get("type"))):
            out[kind][value or "unknown"] = out[kind].get(value or "unknown", 0) + 1
    return out


async def index_archived(redis, manifest: Dict[str, Any]) -> bool:
    """Record an archived run for lists and metrics. False if already there."""
    summary = summary_of(manifest)
    wf = summary["workflow_id"]
    shard = default_sharding.get_shard(wf)
    if not await redis.hsetnx(summaries_key(shard), wf.encode(), json.dumps(summary).encode()):
        return False
    score = utc_timestamp(summary["submitted_at"]) or utc_timestamp(summary["archived_at"]) or 0
    archived = utc_timestamp(summary["archived_at"]) or datetime.now(timezone.utc).timestamp()
    await redis.zadd(archived_index_key(shard), {wf.encode(): score})
    await redis.zadd(listed_key(shard), {wf.encode(): archived})
    await redis.zadd(task_summaries_key(shard), {wf.encode(): archived})
    await redis.hincrby(ARCHIVE_COUNTS, f"runs:{summary['status']}".encode(), 1)
    counts = task_counts(summary["tasks"])
    for kind, key in (("tasks", "status"), ("types", "type")):
        for value, n in counts[key].items():
            await redis.hincrby(ARCHIVE_COUNTS, f"{kind}:{value}".encode(), n)
    return True


async def trim_summaries(redis, task_days: float, run_days: float, now: Optional[float] = None,
                         batch: int = 1000) -> Dict[str, int]:
    """Bound what archived runs keep in Redis: summaries archived more than
    `task_days` ago lose their per-task part (task_count and the counts stay),
    those archived more than `run_days` ago are removed (the run is no longer
    listed; the archive and the metrics' counts keep it). 0: keep forever."""
    now = now or time.time()
    out = {"tasks_dropped": 0, "unlisted": 0}
    for shard in range(default_sharding.num_shards):
        if run_days:
            old = await redis.zrangebyscore(listed_key(shard), "-inf", now - run_days * 86400, start=0, num=batch)
            if old:
                await redis.hdel(summaries_key(shard), *old)
                await redis.zrem(archived_index_key(shard), *old)
                await redis.zrem(listed_key(shard), *old)
                await redis.zrem(task_summaries_key(shard), *old)
                out["unlisted"] += len(old)
        if task_days:
            old = await redis.zrangebyscore(task_summaries_key(shard), "-inf", now - task_days * 86400,
                                            start=0, num=batch)
            for wf in old:
                raw = await redis.hget(summaries_key(shard), wf)
                if raw:
                    summary = json.loads(raw)
                    if "tasks" in summary:
                        summary["task_count"] = len(summary["tasks"])
                        summary["task_counts"] = task_counts(summary.pop("tasks"))
                        await redis.hset(summaries_key(shard), wf, json.dumps(summary).encode())
                        out["tasks_dropped"] += 1
            if old:
                await redis.zrem(task_summaries_key(shard), *old)
    return out


async def index_summaries(redis) -> int:
    """Summaries written before listed/task_summaries existed: indexed once by
    their archive time (one pass over the summaries)."""
    added = 0
    for shard in range(default_sharding.num_shards):
        async for wf, raw in redis.hscan_iter(summaries_key(shard)):
            if await redis.zscore(listed_key(shard), wf) is not None:
                continue
            summary = json.loads(raw)
            archived = utc_timestamp(summary.get("archived_at")) or time.time()
            await redis.zadd(listed_key(shard), {wf: archived})
            if "tasks" in summary:
                await redis.zadd(task_summaries_key(shard), {wf: archived})
            added += 1
    return added


async def archived_tasks(redis, workflow_id: str, summary: Dict[str, Any]) -> List[Dict[str, Any]]:
    """An archived run's per-task summary - from Redis while it is kept there,
    then from the run's manifest in the archive."""
    if "tasks" in summary:
        return summary["tasks"]
    from .archive import archived_run
    manifest = await archived_run(workflow_id)
    return summary_of(manifest)["tasks"] if manifest else []


async def unindex_archived(redis, workflow_id: str) -> None:
    shard = default_sharding.get_shard(workflow_id)
    raw = await redis.hget(summaries_key(shard), workflow_id.encode())
    if raw is None:
        return
    summary = json.loads(raw)
    await redis.hdel(summaries_key(shard), workflow_id.encode())
    await redis.zrem(archived_index_key(shard), workflow_id.encode())
    await redis.zrem(listed_key(shard), workflow_id.encode())
    await redis.zrem(task_summaries_key(shard), workflow_id.encode())
    await redis.hincrby(ARCHIVE_COUNTS, f"runs:{summary['status']}".encode(), -1)
    counts = task_counts(summary["tasks"]) if "tasks" in summary else summary.get("task_counts") or {}
    for kind, key in (("tasks", "status"), ("types", "type")):
        for value, n in (counts.get(key) or {}).items():
            await redis.hincrby(ARCHIVE_COUNTS, f"{kind}:{value}".encode(), -n)


async def archive_counts(redis) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {"runs": {}, "tasks": {}, "types": {}}
    for k, v in (await redis.hgetall(ARCHIVE_COUNTS)).items():
        kind, _, status = _t(k).partition(":")
        if int(v) > 0:
            out.setdefault(kind, {})[status] = int(v)
    return out


# --------------------------------------------------------------------------- backfill

async def backfill_live(redis) -> int:
    """Index live runs from before by_time existed (from the per-shard id sets)."""
    added = 0
    for shard in range(default_sharding.num_shards):
        ids = await redis.smembers(f"{{shard:{shard}}}:index:workflows".encode())
        for raw in ids:
            wf = _t(raw)
            submitted = await redis.hget(default_sharding.get_workflow_key("state", wf).encode(), b"submitted_at")
            if submitted is None:
                continue  # gone (archived / deleted)
            before = await redis.zscore(live_index_key(shard), wf.encode())
            if before is None:
                await index_live(redis, wf, submitted)
                added += 1
    return added


async def backfill_archived(redis, archive, run_days: float = 0) -> int:
    """Summaries for archived runs from before the summaries existed - once
    (a run whose summary was dropped after keep_run_summaries_days must not
    come back at the next start); never for runs archived longer ago than
    `run_days`."""
    if await redis.exists(BACKFILLED):
        return 0
    added = 0
    cutoff = time.time() - run_days * 86400 if run_days else None
    for wf in await archive.archived_ids():          # pointers (0.5.9) and earlier runs/<id>.json
        shard = default_sharding.get_shard(wf)
        if await redis.hexists(summaries_key(shard), wf.encode()):
            continue
        manifest = await archive.get_run(wf)
        if not manifest or (cutoff and (utc_timestamp(manifest.get("archived_at")) or 0) < cutoff):
            continue
        if await index_archived(redis, manifest):
            added += 1
    await redis.set(BACKFILLED, datetime.now(timezone.utc).isoformat())
    return added


# --------------------------------------------------------------------------- reading

async def _newest(redis, count: int) -> List[Tuple[float, str, bool]]:
    """The newest `count` runs: (score, workflow id, archived), newest first."""
    entries = []
    for shard in range(default_sharding.num_shards):
        for archived, key in ((False, live_index_key(shard)), (True, archived_index_key(shard))):
            for wf, score in await redis.zrevrange(key, 0, count - 1, withscores=True):
                entries.append((score, _t(wf), archived))
    entries.sort(key=lambda e: e[0], reverse=True)
    seen, out = set(), []
    for e in entries:                      # a run being archived can be in both briefly
        if e[1] not in seen:
            seen.add(e[1])
            out.append(e)
    return out[:count]


async def _live_entry(redis, workflow_id: str) -> Optional[Dict[str, Any]]:
    raw = await redis.hgetall(default_sharding.get_workflow_key("state", workflow_id).encode())
    return _live_entry_from(workflow_id, raw)


def _live_entry_from(workflow_id: str, raw: Dict) -> Optional[Dict[str, Any]]:
    state = {_t(k): _t(v) for k, v in (raw or {}).items()}
    if not state:
        return None
    return {
        "workflow_id": workflow_id, "archived": False,
        "name": state.get("name", ""), "status": state.get("status", "unknown"),
        "created_at": state.get("submitted_at", ""), "submitted_at": state.get("submitted_at", ""),
        "completed_at": state.get("completed_at", ""), "description": state.get("description", ""),
        **run_times(state),                                   # started_at, finished_at, duration_s - as the report
        "replay_of": state.get("replay_of", ""), "labels": labels_in(state),
        "checks": run_checks.stored(state),
        "task_count": int(state.get("total_tasks") or 0),
        "progress": {"total": int(state.get("total_tasks") or 0),
                     "completed": int(state.get("completed_tasks") or 0),
                     "failed": int(state.get("failed_tasks") or 0),
                     "running": int(state.get("running_tasks") or 0)},
    }


async def run_names(redis, workflow_id: str) -> Dict[str, Any]:
    """A run's name and labels - live (its state) or archived (its summary);
    {"name": None, "labels": []} if unknown."""
    name, raw = await redis.hmget(default_sharding.get_workflow_key("state", workflow_id).encode(), [b"name", b"labels"])
    if name is not None or raw is not None:
        return {"name": _t(name), "labels": labels_in({"labels": _t(raw)})}
    summary = await _archived_summary(redis, workflow_id) or {}
    return {"name": summary.get("name"), "labels": summary.get("labels") or []}


async def _archived_summary(redis, workflow_id: str) -> Optional[Dict[str, Any]]:
    raw = await redis.hget(summaries_key(default_sharding.get_shard(workflow_id)), workflow_id.encode())
    return json.loads(raw) if raw else None


def _archived_entry(summary: Dict[str, Any]) -> Dict[str, Any]:
    tasks = summary.get("tasks", [])
    statuses = task_counts(tasks)["status"] if "tasks" in summary else (summary.get("task_counts") or {}).get("status", {})
    count = lambda s: statuses.get(s, 0)
    total = summary.get("task_count", len(tasks))
    if "duration_s" in summary:
        times = {k: summary.get(k) for k in ("started_at", "finished_at", "duration_s")}
    else:                                                     # a summary from before 0.3.3
        starts = sorted(t["executed_at"] for t in tasks if t.get("executed_at"))
        times = run_times({"submitted_at": summary.get("submitted_at"), "started_at": starts[0] if starts else None,
                           "completed_at": summary.get("completed_at")})
    return {
        "workflow_id": summary["workflow_id"], "archived": True,
        "name": summary.get("name", ""), "status": summary.get("status", "unknown"),
        "created_at": summary.get("submitted_at", ""), "submitted_at": summary.get("submitted_at", ""),
        "completed_at": summary.get("completed_at", ""), "description": "",
        "replay_of": summary.get("replay_of", ""), "labels": summary.get("labels") or [], "task_count": total,
        "checks": summary.get("checks"),
        **times,
        "progress": {"total": total, "completed": count("completed"), "failed": count("failed"),
                     "running": 0},
    }


async def list_runs(redis, limit: int = 100, offset: int = 0, status: Optional[str] = None,
                    exclude_labels: Optional[List[str]] = None) -> Tuple[List[Dict[str, Any]], int]:
    """A page of runs (live and archived), newest first, and the total. Runs
    with one of `exclude_labels` are left out before paging (the UI hides the
    test suite's runs); the total is then the matches found.

    A filter looks at status and labels only - read for all candidates in one
    pipeline - and builds the full entries just for the page. It used to read
    every candidate's whole state, one request each, again for every larger
    window: with a few thousand test runs in Redis, 50 runs without them took
    4 s (tens of thousands of round trips)."""
    exclude = set(exclude_labels or ())
    filtering = bool(status or exclude)
    total = 0
    if not filtering:
        for shard in range(default_sharding.num_shards):
            total += await redis.zcard(live_index_key(shard)) + await redis.zcard(archived_index_key(shard))
    chosen: List[Tuple[str, bool, Optional[Dict[str, Any]]]] = []      # (run, archived, its summary)
    seen: set = set()
    matched, window, exhausted = 0, offset + limit, False
    while True:
        candidates = await _newest(redis, window)
        fresh = [(wf, archived) for _, wf, archived in candidates if wf not in seen]
        seen.update(wf for wf, _ in fresh)
        for (wf, archived), facts in zip(fresh, await _facts(redis, fresh)):
            if facts is None:
                continue
            run_status, labels, summary = facts
            if (status and run_status != status) or (exclude & set(labels)):
                continue
            matched += 1
            if matched > offset and len(chosen) < limit:
                chosen.append((wf, archived, summary))
        exhausted = len(candidates) < window
        if len(chosen) >= limit or exhausted or not filtering:
            break
        window *= 4      # a filter needs more candidates
    page = await _entries(redis, chosen)
    return page, (total if not filtering else matched + (0 if exhausted else 1))


async def _pipelined(redis, calls) -> List[Any]:
    """[(method, args), ...] in one round trip where the client has pipelines."""
    if not calls:
        return []
    if hasattr(redis, "pipeline"):
        pipe = redis.pipeline(transaction=False)
        for method, args in calls:
            getattr(pipe, method)(*args)
        return await pipe.execute()
    return [await getattr(redis, method)(*args) for method, args in calls]


async def _facts(redis, runs: List[Tuple[str, bool]]):
    """For filtering: (status, labels, summary of an archived run) per run, None if gone."""
    calls = [("hget", (summaries_key(default_sharding.get_shard(wf)), wf.encode())) if archived else
             ("hmget", (default_sharding.get_workflow_key("state", wf).encode(), [b"status", b"labels"]))
             for wf, archived in runs]
    out = []
    for (wf, archived), value in zip(runs, await _pipelined(redis, calls)):
        if archived:
            summary = json.loads(value) if value else None
            out.append((summary.get("status", "unknown"), summary.get("labels") or [], summary) if summary else None)
        else:
            run_status, labels = value
            if run_status is None and labels is None:
                out.append(None)
            else:
                out.append((_t(run_status) or "unknown", labels_in({"labels": _t(labels) or "[]"}), None))
    return out


async def _entries(redis, chosen) -> List[Dict[str, Any]]:
    """The full list entries of the page - the live runs' states in one round trip."""
    live = [wf for wf, archived, _ in chosen if not archived]
    states = dict(zip(live, await _pipelined(
        redis, [("hgetall", (default_sharding.get_workflow_key("state", wf).encode(),)) for wf in live])))
    page = []
    for wf, archived, summary in chosen:
        entry = _archived_entry(summary) if archived else _live_entry_from(wf, states.get(wf))
        if entry is not None:
            page.append(entry)
    return page


def _task_entry(task_id, wf, run_name, labels, name, task_type, status, executed_at, finished_at,
                archived, completed_at="", agent=None):
    """One task of the task list: its run (name, labels), when it ran, how long."""
    duration = None
    if executed_at and finished_at:
        try:
            duration = round((datetime.fromisoformat(finished_at) - datetime.fromisoformat(executed_at)).total_seconds(), 3)
        except ValueError:
            pass
    return {"task_id": task_id, "workflow_id": wf, "workflow_name": run_name, "labels": labels,
            "name": name, "task_type": task_type, "status": status,
            "completed_at": completed_at, "executed_at": executed_at, "finished_at": finished_at,
            "duration_s": duration, "archived": archived,
            **({"agent": agent} if agent else {}),
            "state": {"status": status, "completed_at": completed_at, "executed_at": executed_at}}


async def list_tasks(redis, limit: int = 100, offset: int = 0, status: Optional[str] = None,
                     workflow_id: Optional[str] = None,
                     exclude_labels: Optional[List[str]] = None,
                     agents: bool = False) -> Tuple[List[Dict[str, Any]], bool]:
    """A page of tasks of the newest runs (or of one run), with details. Runs
    with one of `exclude_labels` are left out before paging (the UI hides the
    test suite's runs: label "test"). `agents`: only the tasks that are agents
    (core/agents.py rules), each with `agent`: via, model, tokens. Returns
    (tasks, more)."""
    from . import agents as agent_rules
    exclude = set(exclude_labels or ())
    rule = agent_rules.rules() if agents else None

    async def tasks_of(wf: str, archived: bool, run_name: str, labels: List[str]):
        if archived:
            summary = await _archived_summary(redis, wf) or {}
            for t in await archived_tasks(redis, wf, summary):
                agent = agent_rules.list_fields(agent_rules.node_from_summary(t), t["key"], rule) if agents else None
                if agent and t.get("tokens"):
                    agent["tokens"] = t["tokens"]
                if agents and not agent:
                    continue
                done = t.get("completed_at", "")
                yield _task_entry(t["task_id"], wf, summary.get("name", ""), labels, t["key"], t.get("type", ""),
                                  t.get("status", ""), t.get("executed_at", ""), t.get("finished_at") or done,
                                  True, done, agent)
            return
        graph = await run_graph.load(redis, wf)
        # as the report (core/report.py): type, begin and end the same way
        fields = ("status", "completed_at", "executed_at", "started_at", "failed_at", "cancelled_at")
        wanted = [t for t in (graph.tasks if graph else ())
                  if not agents or agent_rules.detect(t, t.get("key", t["id"]), rule) is not None]   # not an agent: not read
        read = fields + (("result",) if agents else ())
        all_values = await _pipelined(redis, [("hmget", (default_sharding.get_task_key(t["id"], wf).encode(),
                                                         [f.encode() for f in read])) for t in wanted])
        for t, values in zip(wanted, all_values):         # a run's tasks in one round trip
            key = t.get("key", t["id"])
            h = dict(zip(fields, (_t(v) or "" for v in values)))
            agent = None
            if agents:
                try:
                    result = json.loads(values[-1]) if values[-1] else None
                except (TypeError, ValueError):
                    result = None
                agent = agent_rules.list_fields(t, key, rule, result)
            yield _task_entry(t["id"], wf, run_name, labels, key,
                              t.get("type") or (t.get("protocol") or "").split("/")[0], h["status"] or "pending",
                              h["started_at"] or h["executed_at"],
                              h["completed_at"] or h["failed_at"] or h["cancelled_at"], False, h["completed_at"], agent)

    if workflow_id:
        live = await redis.exists(default_sharding.get_workflow_key("state", workflow_id).encode())
        runs = [(0.0, workflow_id, not live)]
    else:
        runs = None
    # as list_runs: the runs' names and labels in one round trip, each run read
    # once however far the window grows (every window started from scratch,
    # one request per run and per task - a second for the Tasks page)
    page, matched, window, seen = [], 0, max(10, (offset + limit) // 2), set()
    while True:
        candidates = runs if runs is not None else await _newest(redis, window)
        fresh = [(wf, archived) for _, wf, archived in candidates if wf not in seen]
        seen.update(wf for wf, _ in fresh)
        infos = await _pipelined(redis, [
            ("hget", (summaries_key(default_sharding.get_shard(wf)), wf.encode())) if archived else
            ("hmget", (default_sharding.get_workflow_key("state", wf).encode(), [b"name", b"labels"]))
            for wf, archived in fresh])
        for (wf, archived), info in zip(fresh, infos):
            if archived:
                name, labels = "", (json.loads(info) if info else {}).get("labels") or []
            else:
                name, labels = _t(info[0]) or "", labels_in({"labels": _t(info[1])})
            if exclude & set(labels):
                continue
            async for task in tasks_of(wf, archived, name, labels):
                if status and task["status"] != status:
                    continue
                matched += 1
                if matched > offset and len(page) < limit:
                    page.append(task)
            if len(page) >= limit:
                break
        exhausted = runs is not None or len(candidates) < window
        if len(page) >= limit or exhausted:
            return page, not exhausted or matched > offset + limit
        window *= 4


async def list_files(redis, limit: int = 100, offset: int = 0,
                     exclude_labels: Optional[List[str]] = None) -> Tuple[List[Dict[str, Any]], bool]:
    """A page of the files of the newest runs (core/files.py), newest run
    first - live and archived, runs with one of `exclude_labels` left out.
    Each: the file's record with its run and task. Returns (files, more)."""
    from . import files as run_files
    exclude = set(exclude_labels or ())

    async def files_of(wf: str, archived: bool):
        if archived:
            summary = await _archived_summary(redis, wf) or {}
            for t in await archived_tasks(redis, wf, summary):
                for record in t.get("files") or ():
                    yield t["task_id"], t["key"], t.get("completed_at", ""), record
            return
        graph = await run_graph.load(redis, wf)
        tasks = list(graph.tasks if graph else ())
        values = await _pipelined(redis, [("hmget", (default_sharding.get_task_key(t["id"], wf).encode(),
                                                     [b"files", b"completed_at"])) for t in tasks])
        for t, (raw, done) in zip(tasks, values):
            for record in run_files.records_of({"files": raw}):
                yield t["id"], t.get("key", t["id"]), _t(done) or "", record

    page, matched, window, seen = [], 0, max(10, (offset + limit) // 4), set()
    while True:
        candidates = await _newest(redis, window)
        fresh = [(wf, archived) for _, wf, archived in candidates if wf not in seen]
        seen.update(wf for wf, _ in fresh)
        infos = await _pipelined(redis, [
            ("hget", (summaries_key(default_sharding.get_shard(wf)), wf.encode())) if archived else
            ("hmget", (default_sharding.get_workflow_key("state", wf).encode(), [b"name", b"labels"]))
            for wf, archived in fresh])
        for (wf, archived), info in zip(fresh, infos):
            if archived:
                summary = json.loads(info) if info else {}
                name, labels = summary.get("name", ""), summary.get("labels") or []
            else:
                name, labels = _t(info[0]) or "", labels_in({"labels": _t(info[1])})
            if exclude & set(labels):
                continue
            async for task_id, key, done, record in files_of(wf, archived):
                matched += 1
                if matched > offset and len(page) < limit:
                    page.append({"workflow_id": wf, "workflow_name": name, "labels": labels, "archived": archived,
                                 "task_id": task_id, "task": key, "completed_at": done, **record})
            if len(page) >= limit:
                break
        exhausted = len(candidates) < window
        if len(page) >= limit or exhausted:
            return page, not exhausted or matched > offset + limit
        window *= 4


async def counts(redis) -> Dict[str, Dict[str, int]]:
    """Runs and tasks by status, tasks by type - live (bounded by the archive's
    retention) plus archived (counters). No keyspace SCAN."""
    totals = await archive_counts(redis)
    runs, tasks, types = dict(totals["runs"]), dict(totals["tasks"]), dict(totals.get("types", {}))

    def add(d, k, n=1):
        d[k] = d.get(k, 0) + n

    for shard in range(default_sharding.num_shards):
        for raw in await redis.zrange(live_index_key(shard), 0, -1):
            wf = _t(raw)
            status = await redis.hget(default_sharding.get_workflow_key("state", wf).encode(), b"status")
            if status is None:
                continue
            add(runs, _t(status))
            graph = await run_graph.load(redis, wf)
            for t in (graph.tasks if graph else ()):
                add(tasks, _t(await redis.hget(default_sharding.get_task_key(t["id"], wf).encode(), b"status"))
                    or "pending")
                add(types, (t.get("protocol") or "unknown").split("/")[0])
    return {"runs": runs, "tasks": tasks, "types": types}
