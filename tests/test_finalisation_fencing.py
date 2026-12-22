"""What finishing a run stores belongs to the finish it was computed for, and reads what is stored.

- The checks of a finished run are computed in the background (core/run_checks.record) and can
  wait for their turn (core/evidence.finalising). A run resumed meanwhile has its checks dropped
  and its finish generation moved on (archive.unmark_finished): checks computed for the earlier
  finish are then not stored on it - as a seal of an earlier finish is not committed.
- A run's manifest (archive.build_manifest, what a seal, a verification and the archive are made
  from) lists the tasks as stored, also when this Redis client holds a copy of the graph from
  before a change under an unchanged head.
- A finishing job cancelled while it waits for its turn gives no place away, and the places of an
  event loop that has closed are not kept.

Against the isolated Redis (database TEST_DB) where a test needs one.
"""

import asyncio
import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import archive, commits, evidence, run_checks, run_graph
from gleitzeit.core.sharding import default_sharding as sh

RUN = "run-finish-fencing"


def _task(key, deps=()):
    return {"id": f"{RUN}-{key}", "key": key, "dependencies": [f"{RUN}-{d}" for d in deps],
            "params": {"value": key}, "protocol": "python/v1", "method": "python/execute"}


async def _finished_run(r, head="head-1"):
    tasks = [_task("a"), _task("b", ["a"])]
    await r.hset(sh.get_workflow_key("data", RUN), "workflow", json.dumps({"name": "fence", "tasks": tasks}))
    await r.hset(sh.get_workflow_key("state", RUN), mapping={
        "status": "completed", "name": "fence", "finish_generation": "1", "graph_head": head,
        "completed_at": "2026-12-22T00:00:00"})
    for t in tasks:
        await r.hset(sh.get_task_key(t["id"], RUN), mapping={"status": "completed", "result": json.dumps({"v": 1})})


async def _client():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    return r


@pytest.mark.redis
def test_checks_of_a_finish_are_stored_on_the_run_that_still_has_that_finish():
    async def main():
        r = await _client()
        try:
            await _finished_run(r)
            counts = await run_checks.record(r, RUN)
            return counts, await r.hget(sh.get_workflow_key("state", RUN), "checks")
        finally:
            await r.flushdb()
            await r.aclose()
    counts, stored = asyncio.run(main())
    assert stored is not None and json.loads(stored) == counts


@pytest.mark.redis
def test_checks_of_an_earlier_finish_are_not_stored_after_the_run_was_resumed(monkeypatch):
    real = archive.build_manifest

    async def main():
        r = await _client()

        async def resumed_meanwhile(redis, workflow_id, *a, **kw):
            # after the checks job read the finish it computes for, before it stores them
            built = await real(redis, workflow_id, *a, **kw)
            await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            await archive.unmark_finished(r, RUN)              # the run is active again
            return built
        monkeypatch.setattr(archive, "build_manifest", resumed_meanwhile)
        try:
            await _finished_run(r)
            await run_checks.record(r, RUN)
            return await r.hgetall(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    state = asyncio.run(main())
    assert state[b"finish_generation"] == b"2"
    assert b"checks" not in state, "checks of the earlier finish were stored on the resumed run"


@pytest.mark.redis
def test_a_manifest_lists_the_tasks_as_stored_even_with_a_warm_copy_of_the_graph():
    async def main():
        r = await _client()
        try:
            await _finished_run(r)
            warm = await run_graph.load(r, RUN)                # this client's copy, head-1
            late = _task("late", ["b"])                        # stored beside the history, head unchanged
            await r.hset(commits.nodes_key(RUN), late["id"], json.dumps({"task": late, "v": 1, "pos": 0}))
            await r.hset(sh.get_task_key(late["id"], RUN), mapping={"status": "completed", "result": "1"})
            manifest = await archive.build_manifest(r, RUN, events=False)
            return warm, manifest
        finally:
            await r.flushdb()
            await r.aclose()
    warm, manifest = asyncio.run(main())
    assert not warm.task(f"{RUN}-late")
    assert [t["key"] for t in manifest["tasks"]] == ["a", "b", "late"], \
        "the manifest listed the tasks of a copy of the graph, not the stored graph"


def test_a_finishing_job_cancelled_while_it_waits_gives_no_place_away():
    async def main():
        places = evidence.finalising()
        held, release = asyncio.Event(), asyncio.Event()

        async def holder():
            async with evidence.finalising():
                held.set()
                await release.wait()

        async def waiter():
            async with evidence.finalising():
                return "ran"
        first = asyncio.ensure_future(holder())
        await held.wait()
        waiting = asyncio.ensure_future(waiter())
        await asyncio.sleep(0)
        waiting.cancel()
        release.set()
        await first
        with pytest.raises(asyncio.CancelledError):
            await waiting
        after = await asyncio.wait_for(waiter(), 1)
        return after, places.locked()
    after, locked = asyncio.run(main())
    assert after == "ran" and locked is False


def test_the_places_of_closed_event_loops_are_not_kept():
    async def touch():
        evidence.finalising()
    for _ in range(3):
        asyncio.run(touch())

    async def current():
        evidence.finalising()
        return asyncio.get_running_loop()
    loop = asyncio.run(current())
    assert all(not kept.is_closed() or kept is loop for kept in list(evidence._PLACES)), \
        "places of closed event loops were kept"
    assert len(evidence._PLACES) <= 1
