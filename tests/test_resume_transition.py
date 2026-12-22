"""Publishing a resumed state, with the real resume and the
real archiver.

The dependency worker's real handle_workflow_resume runs on a worker built for the test (its Redis
client and event store; nothing else of a running worker is needed). The archiver's real functions
(archive.index_finished_runs, run_checks.backfill, run_checks.record, archive.mark_finished) run
against the same isolated Redis. Interleavings are placed by a client that runs a hook right after
the resume's step that moves the run's finish generation on - whatever form that step takes - or
right after another named command; each test asserts that its hook actually ran.

Invariant: once the resume has taken effect, the run carries no finished membership, completion
timestamp or stored checks from the earlier finish, and nothing still outstanding (a scan that read
before, a backfill right after the finish was undone, a delayed checks write) restores them. The next
finish works normally. Controls: a run whose state disappears is not recreated; a run from before
finish generations resumes and is handled the same.

Against the isolated Redis (database TEST_DB).
"""

import asyncio
import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import archive, run_checks
from gleitzeit.core.event_store import EventStore
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.dependency_worker import DependencyWorker

pytestmark = pytest.mark.redis
RUN = "run-resume-transition"


def _state_key():
    return sh.get_workflow_key("state", RUN)


def _finished_key():
    return archive.finished_index_key(sh.get_shard(RUN))


async def _failed_run(r, with_generation=True, listed=True, with_checks=True):
    """A run that failed (one of two tasks), as the dependency worker leaves it - its real shard."""
    tasks = [{"id": f"{RUN}-a", "key": "a", "dependencies": [], "params": {"value": "a"},
              "protocol": "python/v1", "method": "python/execute"},
             {"id": f"{RUN}-b", "key": "b", "dependencies": [], "params": {"value": "b"},
              "protocol": "python/v1", "method": "python/execute"}]
    await r.hset(sh.get_workflow_key("data", RUN), "workflow", json.dumps({"name": "resume", "tasks": tasks}))
    state = {"status": "failed", "name": "resume", "graph_head": "head-1", "failed_tasks": "1",
             "completed_at": "2026-12-22T00:00:00", "submitted_at": "2026-12-21T23:59:00"}
    if with_generation:
        state["finish_generation"] = "1"
    if with_checks:
        state["checks"] = json.dumps({"problem": 1, "warning": 0, "info": 0})
    await r.hset(_state_key(), mapping=state)
    await r.hset(sh.get_task_key(f"{RUN}-a", RUN), mapping={"status": "completed", "result": json.dumps(1)})
    await r.hset(sh.get_task_key(f"{RUN}-b", RUN), mapping={"status": "failed", "error": "boom"})
    await r.sadd(sh.get_workflow_key("tasks:failed", RUN), f"{RUN}-b")
    await r.sadd(sh.get_workflow_key("tasks:completed", RUN), f"{RUN}-a")
    shard = sh.get_shard(RUN)
    await r.zadd(f"{{shard:{shard}}}:workflows:by_status:failed", {RUN: 1.0})
    if listed:
        await r.zadd(_finished_key(), {RUN: 1.0})


class _Hooked:
    """The Redis client; runs `hook()` once, right after the first command (or transaction) after
    which `when()` is true."""

    def __init__(self, redis, when, hook):
        self._redis, self._when, self._hook, self.fired = redis, when, hook, False

    async def _after(self):
        if not self.fired and await self._when():
            self.fired = True
            await self._hook()

    def __getattr__(self, name):
        target = getattr(self._redis, name)
        if name == "pipeline":
            outer = self

            def pipeline(*a, **kw):
                pipe = target(*a, **kw)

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
                        await outer._after()
                        return out
                return Pipe()
            return pipeline
        if not callable(target):
            return target

        def step(*a, **kw):
            out = target(*a, **kw)
            if not hasattr(out, "__await__"):
                return out

            async def then():
                value = await out
                await self._after()
                return value
            return then()
        return step


def _worker(redis):
    worker = DependencyWorker.__new__(DependencyWorker)          # no running worker needed
    worker.redis = redis
    worker.event_store = EventStore(redis, config={"max_events_per_workflow": 1000, "event_ttl_seconds": 3600})
    return worker


async def _resume(redis):
    await _worker(redis).handle_workflow_resume(RUN, {"task_ids": json.dumps([f"{RUN}-b"])})


def _generation_moved(r, start):
    async def when():
        return (await r.hget(_state_key(), "finish_generation") or b"0") != start
    return when


async def _client():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    return r


async def _end_state(r):
    return {"listed": await r.zscore(_finished_key(), RUN), "state": await r.hgetall(_state_key())}


def _assert_resumed(end, generation=b"2"):
    state = end["state"]
    assert state.get(b"status") == b"running"
    assert state.get(b"finish_generation") == generation
    assert end["listed"] is None, "the resumed run is listed as finished"
    assert b"checks" not in state, "the resumed run carries checks of the earlier finish"
    assert b"completed_at" not in state, "the resumed run carries the earlier completion time"


def test_the_archiver_right_after_the_finish_is_undone_restores_nothing():
    """Index repair and backfill run immediately after the resume's step that undoes the finish."""
    async def main():
        r = await _client()
        try:
            await _failed_run(r)

            async def archiver():
                await archive.index_finished_runs(r)
                await run_checks.backfill(r)
            hooked = _Hooked(r, _generation_moved(r, b"1"), archiver)
            await _resume(hooked)
            return hooked.fired, await _end_state(r)
        finally:
            await r.flushdb()
            await r.aclose()
    fired, end = asyncio.run(main())
    assert fired, "the archiver did not run inside the resume"
    _assert_resumed(end)


def test_a_scan_that_read_before_the_resume_restores_nothing():
    """The indexer reads the failed run, the whole resume runs, then the indexer goes on."""
    async def main():
        r = await _client()
        try:
            await _failed_run(r, listed=False)                 # the indexer would list it
            reads = {"n": 0}

            async def after_status_read():
                reads["n"] += 1
                return reads["n"] == 1
            indexer = _Hooked(r, after_status_read, lambda: _resume(r))
            await archive.index_finished_runs(_OnlyCommand(indexer, "hmget"))
            await run_checks.backfill(r)
            return indexer.fired, await _end_state(r)
        finally:
            await r.flushdb()
            await r.aclose()
    fired, end = asyncio.run(main())
    assert fired
    _assert_resumed(end)


class _OnlyCommand:
    """Routes one command through a hooked client and every other one to its plain client."""

    def __init__(self, hooked, name):
        self._hooked, self._name = hooked, name

    def __getattr__(self, attr):
        return getattr(self._hooked if attr == self._name else self._hooked._redis, attr)


def test_a_delayed_checks_write_of_the_earlier_finish_restores_nothing(monkeypatch):
    """The earlier finish's checks job computes, is held, the resume runs, then it writes."""
    real = archive.build_manifest
    gate = {}

    async def held(redis, workflow_id, *a, **kw):
        built = await real(redis, workflow_id, *a, **kw)
        gate["computed"].set()
        await gate["release"].wait()
        return built
    monkeypatch.setattr(archive, "build_manifest", held)

    async def main():
        r = await _client()
        gate["computed"], gate["release"] = asyncio.Event(), asyncio.Event()
        try:
            await _failed_run(r, with_checks=False)
            job = asyncio.ensure_future(run_checks.record(r, RUN, generation=1))
            await gate["computed"].wait()
            monkeypatch.setattr(archive, "build_manifest", real)
            await _resume(r)
            gate["release"].set()
            await job
            return await _end_state(r)
        finally:
            await r.flushdb()
            await r.aclose()
    _assert_resumed(asyncio.run(main()))


def test_the_next_finish_after_a_resume_works_normally(monkeypatch):
    async def no_seal(redis, workflow_id):
        return None
    monkeypatch.setattr(archive, "_seal", no_seal)

    async def main():
        r = await _client()
        try:
            await _failed_run(r)
            await _resume(r)
            await r.hset(_state_key(), mapping={"status": "completed", "completed_at": "2026-12-22T01:00:00"})
            await archive.mark_finished(r, RUN)                # the next finish
            await asyncio.wait_for(asyncio.gather(*list(archive._BACKGROUND), return_exceptions=True), 10)
            return await _end_state(r)
        finally:
            await r.flushdb()
            await r.aclose()
    end = asyncio.run(main())
    assert end["listed"] is not None
    assert end["state"][b"finish_generation"] == b"3"
    assert b"checks" in end["state"]


def test_a_run_whose_state_disappears_during_the_resume_is_not_recreated():
    async def main():
        r = await _client()
        try:
            await _failed_run(r)

            async def deleted():
                await r.delete(_state_key())

            reads = {"n": 0}

            async def after_first_read():
                reads["n"] += 1
                return reads["n"] == 1
            hooked = _Hooked(r, after_first_read, deleted)
            await _resume(hooked)
            return hooked.fired, await r.exists(_state_key())
        finally:
            await r.flushdb()
            await r.aclose()
    fired, exists = asyncio.run(main())
    assert fired
    assert exists == 0, "the resume recreated the state of a run that was gone"


def test_a_run_from_before_finish_generations_resumes_the_same():
    async def main():
        r = await _client()
        try:
            await _failed_run(r, with_generation=False)

            async def archiver():
                await archive.index_finished_runs(r)
                await run_checks.backfill(r)
            hooked = _Hooked(r, _generation_moved(r, b"0"), archiver)
            await _resume(hooked)
            return hooked.fired, await _end_state(r)
        finally:
            await r.flushdb()
            await r.aclose()
    fired, end = asyncio.run(main())
    assert fired
    _assert_resumed(end, generation=b"1")
