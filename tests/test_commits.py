"""A run's history: content-addressed objects and commits (core/objects.py, core/commits.py)."""

import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import commits, objects, run_graph
from gleitzeit.core.sharding import default_sharding as sh


def test_canonical_json_and_address_are_stable():
    a = {"b": 1, "a": [1, "ü"], "c": {"y": None, "x": True}}
    b = {"c": {"x": True, "y": None}, "a": [1, "ü"], "b": 1}
    assert objects.canonical(a) == objects.canonical(b) == '{"a":[1,"ü"],"b":1,"c":{"x":true,"y":null}}'.encode()
    assert objects.address(a) == objects.address(b)
    assert objects.address(a).startswith("sha256:") and len(objects.address(a)) == 7 + 64
    assert objects.verify(objects.address(a), objects.canonical(a))
    assert not objects.verify(objects.address(a), objects.canonical({**a, "b": 2}))


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def task(tid, key, deps=()):
    return {"id": tid, "key": key, "type": "python", "protocol": "python/v1", "method": "python/execute",
            "dependencies": list(deps), "params": {"code": "result = 1"}}


async def _run(r, wf="workflow-commits", status="running"):
    definition = {"name": "c", "tasks": [{"id": "a", "type": "python", "params": {"code": "result = 1"}}]}
    tasks = [task("id-a", "a")]
    await r.hset(sh.get_workflow_key("data", wf), "workflow", json.dumps({"name": "c", "tasks": tasks}))
    await r.hset(sh.get_workflow_key("state", wf), mapping={"status": status, "total_tasks": 1, "pending_tasks": 0})
    v0 = await commits.commit_definition(r, wf, definition, tasks)
    return wf, v0


@pytest.mark.redis
@pytest.mark.asyncio
async def test_v0_is_the_definition_and_idempotent(r):
    wf, v0 = await _run(r)
    assert await commits.commit_definition(r, wf, {"other": True}, []) == v0     # redelivered load
    history = await commits.history(r, wf)
    assert [c["version"] for c in history] == [0] and history[0]["cause"]["kind"] == "submitted"
    assert history[0]["definition"] == objects.address(
        {"name": "c", "tasks": [{"id": "a", "type": "python", "params": {"code": "result = 1"}}]})
    assert await commits.verify_chain(r, wf) == []
    state = await r.hgetall(sh.get_workflow_key("state", wf))
    assert state[b"total_tasks"] == b"1"                    # v0 does not count (the DependencyWorker does)


@pytest.mark.redis
@pytest.mark.asyncio
async def test_commit_adds_nodes_counts_them_and_extends_the_graph(r):
    wf, v0 = await _run(r)
    addr, version = await commits.commit_nodes(r, wf, v0, [task("id-b", "b", ["id-a"]), task("id-c", "c", ["id-b"])],
                                               {"kind": "added", "author": "planner"})
    assert version == 1 and (await commits.head(r, wf)) == (addr, 1)
    state = await r.hgetall(sh.get_workflow_key("state", wf))
    assert (state[b"total_tasks"], state[b"pending_tasks"]) == (b"3", b"2")
    graph = await run_graph.load(r, wf)
    assert graph.task_ids == ["id-a", "id-b", "id-c"] and graph.id_of("c") == "id-c"
    assert graph.dependents("id-a") == ["id-b"]
    assert (await run_graph.dependency_map(r, wf))["id-c"] == ["id-b"]
    assert set(await run_graph.task_ids(r, wf)) >= {"id-b", "id-c"}
    history = await commits.history(r, wf)
    assert history[1]["parent"] == v0 and history[1]["cause"] == {"kind": "added", "author": "planner"}
    assert await commits.verify_chain(r, wf) == []


@pytest.mark.redis
@pytest.mark.asyncio
async def test_a_stale_parent_is_a_conflict(r):
    wf, v0 = await _run(r)
    await commits.commit_nodes(r, wf, v0, [task("id-b", "b")], {"kind": "added"})
    with pytest.raises(commits.CommitConflict):
        await commits.commit_nodes(r, wf, v0, [task("id-x", "x")], {"kind": "added"})
    assert (await run_graph.load(r, wf)).id_of("x") is None          # nothing of it was written


@pytest.mark.redis
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "loaded"])
async def test_no_nodes_for_a_run_that_is_not_active(r, status):
    wf, v0 = await _run(r, status=status)
    with pytest.raises(commits.NotAddable):
        await commits.commit_nodes(r, wf, v0, [task("id-b", "b")], {"kind": "added"})
    assert (await r.hget(sh.get_workflow_key("state", wf), "total_tasks")) == b"1"


@pytest.mark.redis
@pytest.mark.asyncio
async def test_tampering_is_detected(r):
    wf, v0 = await _run(r)
    _, _ = await commits.commit_nodes(r, wf, v0, [task("id-b", "b")], {"kind": "added"})
    node = objects.address(task("id-b", "b"))
    altered = json.loads(await r.hget(commits.objects_key(wf), node))
    altered["params"]["code"] = "result = 2"
    await r.hset(commits.objects_key(wf), node, objects.canonical(altered))
    assert any("altered" in p for p in await commits.verify_chain(r, wf))


@pytest.mark.redis
@pytest.mark.asyncio
async def test_a_run_from_before_commits_gets_v0_from_its_definition(r):
    wf = "workflow-old"
    await r.hset(sh.get_workflow_key("data", wf), "workflow", json.dumps({"name": "o", "tasks": [task("id-a", "a")]}))
    await r.hset(sh.get_workflow_key("state", wf), mapping={"status": "running", "total_tasks": 1})
    v0 = await commits.ensure_definition_commit(r, wf)
    assert v0 and await commits.verify_chain(r, wf) == []


@pytest.mark.redis
@pytest.mark.asyncio
async def test_the_same_definition_has_the_same_address_in_every_run(r):
    definition = {"name": "d", "tasks": [{"id": "a", "type": "python", "params": {"code": "result = 1"}}]}
    addresses = []
    for wf in ("workflow-one", "workflow-two"):
        await r.hset(sh.get_workflow_key("state", wf), mapping={"status": "loaded"})
        await commits.commit_definition(r, wf, {**definition, "workflow_id": wf}, [task(f"{wf}-a", "a")])
        addresses.append((await commits.history(r, wf))[0]["definition"])
    assert addresses[0] == addresses[1] == objects.address(definition)


@pytest.mark.redis
@pytest.mark.asyncio
async def test_an_archived_manifest_keeps_the_history(r):
    from gleitzeit.core.archive import ManifestRedis, build_manifest
    wf, v0 = await _run(r)
    await commits.commit_nodes(r, wf, v0, [task("id-b", "b", ["id-a"])], {"kind": "added", "author": "x"})
    manifest = json.loads(json.dumps(await build_manifest(r, wf)))        # as stored
    assert [t["key"] for t in manifest["tasks"]] == ["a", "b"]             # the tasks at HEAD
    view = ManifestRedis(manifest)
    assert [c["version"] for c in await commits.history(view, wf)] == [0, 1]
    assert await commits.verify_chain(view, wf) == []
    assert (await run_graph.load(view, wf)).task_ids == ["id-a", "id-b"]
    assert [t["key"] for t in (await commits.graph_at(view, wf, 0))["tasks"]] == ["a"]


@pytest.mark.redis
@pytest.mark.asyncio
async def test_a_run_does_not_finish_when_tasks_were_added_meanwhile(r):
    from gleitzeit.workers.dependency_worker import _FINISH_LUA
    wf, v0 = await _run(r)
    state = sh.get_workflow_key("state", wf)
    final = "completed,completed_with_skips,completed_with_failures,failed,cancelled"
    counted = "1"                                   # what the DependencyWorker counted with
    await commits.commit_nodes(r, wf, v0, [task("id-b", "b")], {"kind": "added"})
    assert await r.eval(_FINISH_LUA, 1, state, "completed", counted, final) == 0
    assert await r.hget(state, "status") == b"running"
    assert await r.eval(_FINISH_LUA, 1, state, "completed", "2", final) == 1
    assert await r.eval(_FINISH_LUA, 1, state, "failed", "2", final) == 0       # finished already


# ---------------------------------------------------------------- backup to the archive store

@pytest.fixture
def archive(tmp_path, monkeypatch):
    from gleitzeit.core.archive import Archive, FileSystemStore
    monkeypatch.setattr(commits, "_backup", True)
    return Archive(FileSystemStore(str(tmp_path)), {"keep_in_archive_days": 1})


@pytest.mark.redis
@pytest.mark.asyncio
async def test_each_commit_is_backed_up_through_the_outbox(r, archive):
    from gleitzeit.core.archive import backup_commit, backup_status
    wf, v0 = await _run(r)
    v1, _ = await commits.commit_nodes(r, wf, v0, [task("id-b", "b")], {"kind": "added"})
    entries = await r.xrange(commits.outbox_key(wf))
    assert [(e[1][b"commit"].decode(), e[1][b"version"]) for e in entries] == [(v0, b"0"), (v1, b"1")]
    assert (await backup_status(r, archive, wf))["state"] == "not backed up yet"

    await backup_commit(r, archive, wf, v0, 0)
    assert await backup_status(r, archive, wf) == {"state": "behind", "behind": 1, "backed_up_head": v0}
    await backup_commit(r, archive, wf, v1, 1)
    await backup_commit(r, archive, wf, v0, 0)                       # late redelivery: the ref stays
    assert (await backup_status(r, archive, wf))["state"] == "in_sync"
    for c in await commits.history(r, wf):                           # every object is in the store, intact
        for ref in [c["address"]] + c["nodes"] + ([c["definition"]] if c.get("definition") else []):
            assert objects.verify(ref, await archive.get_object(ref))

    # the history in Redis rewritten (a different v1): the external head exposes it
    await r.delete(commits.commits_key(wf))
    await r.rpush(commits.commits_key(wf), v0)
    assert (await backup_status(r, archive, wf))["state"] == "differs"


@pytest.mark.redis
@pytest.mark.asyncio
async def test_garbage_collection_keeps_live_histories(r, archive):
    import time
    from gleitzeit.core.archive import backup_commit, collect_garbage
    wf, v0 = await _run(r)
    await backup_commit(r, archive, wf, v0, 0)
    await archive.store.put("objects/sha256/00/orphan", b"{}")
    await collect_garbage(archive, time.time(), None)                   # records the orphan
    await collect_garbage(archive, time.time() + 7200, None)            # deletes it (two-pass sweep)
    assert await archive.get_object(v0) is not None                   # reachable from the live run's ref
    assert not await archive.store.exists("objects/sha256/00/orphan")


@pytest.mark.redis
@pytest.mark.asyncio
async def test_archiving_writes_the_history_and_the_ref(r, archive):
    from gleitzeit.core.archive import archive_run
    wf, v0 = await _run(r)
    v1, _ = await commits.commit_nodes(r, wf, v0, [task("id-b", "b")], {"kind": "added"})
    await r.hset(sh.get_workflow_key("state", wf), "status", "completed")
    await archive_run(r, archive, wf)
    assert (await archive.get_ref(wf))["head"] == v1 and await archive.get_object(v1) is not None
    assert await r.exists(commits.objects_key(wf)) == 0               # gone from Redis


@pytest.mark.redis
@pytest.mark.asyncio
async def test_maps_expanding_at_once_stay_within_the_run_limit(r, monkeypatch):
    """The limit was checked once before the commit loop: two maps expanding at
    the same time each passed it and together went over it (audit 0.5.6, C5).
    Checked against the HEAD each commit builds on, one of them fails."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gleitzeit.core import mapping
    from gleitzeit.workers.dependency_worker import DependencyWorker
    wf, _ = await _run(r)
    monkeypatch.setattr(mapping, "MAX_RUN_TASKS", 8)                  # 1 task + 2 x 4 would be 9
    failed = []

    async def fail(workflow_id, collector_id, error):
        failed.append((collector_id, error))
    worker = SimpleNamespace(redis=r, COMMIT_ATTEMPTS=100, _fail_collector=fail,
                             _decide=AsyncMock(return_value=([], [])), _task_outcomes=AsyncMock(return_value={}))
    made = {m: [task(f"{m}-{i}", f"{m}[{i}]") for i in range(4)] for m in ("m1", "m2")}
    await asyncio.gather(*[DependencyWorker._commit_instances(worker, wf, m, made[m], {"kind": "map", "task": m})
                           for m in ("m1", "m2")])
    graph = await run_graph.load(r, wf, cached=False)
    assert len(graph.tasks) <= 8 and len(failed) == 1 and "at most 8" in failed[0][1]


@pytest.mark.redis
@pytest.mark.asyncio
async def test_an_expansion_taken_over_from_a_slow_worker_is_not_committed_twice(r):
    """A worker slow at an expansion (no heartbeat for 60 s) was taken for dead;
    the other expanded too, and when the first one finished, both commits stood -
    other ids, same names: every item ran twice (audit 0.5.6, C6)."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gleitzeit.workers.dependency_worker import DependencyWorker
    wf, _ = await _run(r)
    worker = SimpleNamespace(redis=r, COMMIT_ATTEMPTS=100, _fail_collector=AsyncMock(),
                             _decide=AsyncMock(return_value=(["x"], [])), _task_outcomes=AsyncMock(return_value={}))
    first = [task(f"slow-{i}", f"m[{i}]") for i in range(3)]
    second = [task(f"fast-{i}", f"m[{i}]") for i in range(3)]          # the same items, new ids
    await DependencyWorker._commit_instances(worker, wf, "m", second, {"kind": "map", "task": "m"})
    assert await DependencyWorker._commit_instances(worker, wf, "m", first, {"kind": "map", "task": "m"}) == ([], [])
    graph = await run_graph.load(r, wf, cached=False)
    assert sorted(t["key"] for t in graph.tasks) == ["a", "m[0]", "m[1]", "m[2]"]
    assert graph.id_of("m[0]") == "fast-0"
