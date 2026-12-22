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
import inspect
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


@pytest.mark.redis
def test_a_checks_job_that_starts_after_a_resume_stores_nothing(monkeypatch):
    """The checks job of a finish waits before it starts (a moment to settle, then its turn). A run
    resumed in that time - as the dependency worker resumes it: unmark_finished, then the status
    `running` - gets no checks from it, even though the job reads the run only after the resume."""
    async def no_seal(redis, workflow_id):
        return None
    monkeypatch.setattr(archive, "_seal", no_seal)               # this test is about the checks job

    async def main():
        r = await _client()
        try:
            await _finished_run(r)
            await r.hset(sh.get_workflow_key("state", RUN), "finish_generation", "0")
            await archive.mark_finished(r, RUN)                    # finish 1; its checks job is queued
            await archive.unmark_finished(r, RUN)                  # resumed before the job starts
            await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            jobs = list(archive._BACKGROUND)
            await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), 10)
            return await r.hgetall(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    state = asyncio.run(main())
    assert state[b"finish_generation"] == b"2" and state[b"status"] == b"running"
    assert b"checks" not in state, "the checks job of the earlier finish stored checks on the resumed run"


class _EveryStep:
    """The Redis client, running `between()` after each command or transaction it carries out - a
    background job's write landing between two steps of whatever runs on it."""

    def __init__(self, redis, between):
        self._redis, self._between = redis, between
        self.steps = 0

    def __getattr__(self, name):
        attr = getattr(self._redis, name)
        if name == "pipeline":
            outer = self

            def pipeline(*a, **kw):
                pipe = attr(*a, **kw)

                class Pipe:
                    async def __aenter__(self):
                        await pipe.__aenter__()
                        return self

                    async def __aexit__(self, *exc):
                        return await pipe.__aexit__(*exc)

                    def __getattr__(self, n):
                        return getattr(pipe, n)

                    async def execute(self, *x, **y):
                        out = await pipe.execute(*x, **y)
                        outer.steps += 1
                        await outer._between()
                        return out
                return Pipe()
            return pipeline
        if not callable(attr):
            return attr

        def step(*a, **kw):
            out = attr(*a, **kw)
            if not inspect.isawaitable(out):
                return out

            async def then():
                value = await out
                self.steps += 1
                await self._between()
                return value
            return then()
        return step


@pytest.mark.redis
def test_checks_of_the_earlier_finish_cannot_land_inside_a_resume():
    """Undoing a finish removes its checks and moves the finish generation on, as one step: a
    write of the earlier finish's checks between any two of its commands leaves nothing behind."""
    async def main():
        r = await _client()
        try:
            await _finished_run(r)
            state = sh.get_workflow_key("state", RUN).encode()

            async def earlier_finish_writes():
                await r.eval(run_checks._SET_IF_THERE, 1, state, '{"problem": 9}', b"1")
            stepped = _EveryStep(r, earlier_finish_writes)
            await archive.unmark_finished(stepped, RUN)
            return await r.hgetall(state), stepped.steps
        finally:
            await r.flushdb()
            await r.aclose()
    state, steps = asyncio.run(main())
    assert steps >= 1, "no step of the resume was observed"
    assert state[b"finish_generation"] == b"2"
    assert b"checks" not in state, "checks of the earlier finish were stored inside the resume"


# ------------------------------------------------------------------------- the archiver's backfill

class _AfterFirst:
    """The Redis client, running `hook()` once, right after the first `name` command (with its first
    argument `key`, if given) completes."""

    def __init__(self, redis, name, hook, key=None):
        self._redis, self._name, self._hook, self._key, self.fired = redis, name, hook, key, False

    def __getattr__(self, attr):
        target = getattr(self._redis, attr)
        if attr != self._name or not callable(target):
            return target

        async def wrapped(*a, **kw):
            out = await target(*a, **kw)
            if not self.fired and (self._key is None or (a and a[0] == self._key)):
                self.fired = True
                await self._hook()
            return out
        return wrapped


async def _listed_finished(r, with_generation=True):
    await _finished_run(r)
    if not with_generation:                                  # a run from before finish generations
        await r.hdel(sh.get_workflow_key("state", RUN), "finish_generation")
    await r.zadd(archive.finished_index_key(sh.get_shard(RUN)), {RUN: 1.0})


@pytest.mark.redis
@pytest.mark.parametrize("with_generation", [True, False], ids=["finished", "historical"])
def test_the_archivers_backfill_stores_the_checks_of_a_finished_run(with_generation):
    async def main():
        r = await _client()
        try:
            await _listed_finished(r, with_generation)
            done = await run_checks.backfill(r)
            return done, await r.hget(sh.get_workflow_key("state", RUN), "checks")
        finally:
            await r.flushdb()
            await r.aclose()
    done, stored = asyncio.run(main())
    assert done == 1 and stored is not None


@pytest.mark.redis
@pytest.mark.parametrize("status_set", [True, False], ids=["resumed-running", "resumed-before-status"])
def test_a_backfill_after_its_scan_never_attaches_checks_to_a_resumed_run(status_set):
    """The archiver lists finished runs, then computes their checks one at a time. A run resumed
    after the list was taken - also in the gap after unmark_finished returned and before the
    dependency worker sets `running`, when the status still says the old finish - gets none."""
    async def main():
        r = await _client()
        try:
            await _listed_finished(r)

            async def resume():
                await archive.unmark_finished(r, RUN)
                if status_set:
                    await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            # after the scan of the run's own shard: the run is on the list that was taken
            stepped = _AfterFirst(r, "zrevrange", resume, key=archive.finished_index_key(sh.get_shard(RUN)))
            await run_checks.backfill(stepped)
            return stepped.fired, await r.hgetall(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    fired, state = asyncio.run(main())
    assert fired and state[b"finish_generation"] == b"2"
    assert b"checks" not in state, "the backfill attached checks of the earlier finish to the resumed run"


@pytest.mark.redis
def test_a_run_resumed_while_its_backfill_computes_gets_no_checks(monkeypatch):
    real = archive.build_manifest

    async def main():
        r = await _client()

        async def resumed_meanwhile(redis, workflow_id, *a, **kw):
            built = await real(redis, workflow_id, *a, **kw)
            await archive.unmark_finished(r, RUN)
            await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            return built
        monkeypatch.setattr(archive, "build_manifest", resumed_meanwhile)
        try:
            await _listed_finished(r)
            await run_checks.backfill(r)
            return await r.hgetall(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    state = asyncio.run(main())
    assert b"checks" not in state


@pytest.mark.redis
def test_a_backfill_never_brings_back_a_deleted_run():
    async def main():
        r = await _client()
        try:
            await _listed_finished(r)

            async def delete():
                await r.delete(sh.get_workflow_key("state", RUN))
            await run_checks.backfill(_AfterFirst(r, "zrevrange", delete,
                                                  key=archive.finished_index_key(sh.get_shard(RUN))))
            return await r.exists(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    assert asyncio.run(main()) == 0


# ------------------------------------------------------------------------- archiver start: index, then backfill

async def _unlisted_failed(r, with_generation=True):
    """A finished (failed) run missing from the finished index - as runs from before it."""
    await _finished_run(r)
    await r.hset(sh.get_workflow_key("state", RUN), "status", "failed")
    if not with_generation:
        await r.hdel(sh.get_workflow_key("state", RUN), "finish_generation")


async def _archiver_start(redis):
    """The archive worker's start, in its order: index the finished runs, then backfill checks."""
    await archive.index_finished_runs(redis)
    return await run_checks.backfill(redis)


def _listed(r):
    return r.zscore(archive.finished_index_key(sh.get_shard(RUN)), RUN)


@pytest.mark.redis
def test_an_indexer_that_read_a_finish_before_a_resume_does_not_list_the_resumed_run():
    """The indexer reads a failed run's status, the run is resumed (taken off the list, generation
    moved on, status running), then the indexer would add it from what it read: it is not listed,
    and the backfill that follows gives it no checks."""
    async def main():
        r = await _client()
        try:
            await _unlisted_failed(r)

            async def resume():
                await archive.unmark_finished(r, RUN)
                await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            stepped = _AfterFirst(r, "hmget", resume)
            await _archiver_start(stepped)
            return stepped.fired, await _listed(r), await r.hgetall(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    fired, listed, state = asyncio.run(main())
    assert fired and state[b"status"] == b"running"
    assert listed is None, "the indexer listed a resumed run as finished from a stale read"
    assert b"checks" not in state


@pytest.mark.redis
def test_a_run_indexed_in_the_resume_gap_gets_no_checks_once_running():
    """The indexer scans after unmark_finished returned and before the status says running (the
    status still shows the failed finish). The backfill after it gives the running run no checks."""
    async def main():
        r = await _client()
        try:
            await _unlisted_failed(r)
            await archive.unmark_finished(r, RUN)             # the resume, before its status write
            await archive.index_finished_runs(r)
            await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            await run_checks.backfill(r)
            return await r.hgetall(sh.get_workflow_key("state", RUN))
        finally:
            await r.flushdb()
            await r.aclose()
    state = asyncio.run(main())
    assert state[b"status"] == b"running"
    assert b"checks" not in state, "the backfill attached checks to a run resumed during the indexer's scan"


@pytest.mark.redis
@pytest.mark.parametrize("with_generation", [True, False], ids=["finished", "historical"])
def test_archiver_start_lists_and_backfills_an_unlisted_finished_run(with_generation):
    async def main():
        r = await _client()
        try:
            await _unlisted_failed(r, with_generation)
            done = await _archiver_start(r)
            return done, await _listed(r), await r.hget(sh.get_workflow_key("state", RUN), "checks")
        finally:
            await r.flushdb()
            await r.aclose()
    done, listed, checks = asyncio.run(main())
    assert done == 1 and listed is not None and checks is not None


@pytest.mark.redis
def test_archiver_start_neither_lists_nor_backfills_an_active_run():
    async def main():
        r = await _client()
        try:
            await _finished_run(r)
            await r.hset(sh.get_workflow_key("state", RUN), "status", "running")
            done = await _archiver_start(r)
            return done, await _listed(r), await r.hget(sh.get_workflow_key("state", RUN), "checks")
        finally:
            await r.flushdb()
            await r.aclose()
    done, listed, checks = asyncio.run(main())
    assert (done, listed, checks) == (0, None, None)
