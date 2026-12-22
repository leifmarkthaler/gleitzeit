"""The computing part of finishing a run does not hold up the worker's event loop.

A run's evidence records and their root (core/evidence.seal) and its checks report
(core/run_checks.record) are pure computation over the run's manifest - a large run's take
seconds, much of it in stretches that never return to the loop. They run in a worker thread; the
loop goes on with its other work meanwhile (a run's dispatch: one Redis round trip per turn).
Large values the records need are still read from the worker's Redis, on its loop.

Here the computation is made deliberately slow (a stretch of 300 ms that never yields) and a
heartbeat on the loop records the longest stretch without a turn. The seal still verifies, and its
records are the ones computed directly. Against the isolated Redis (database TEST_DB).
"""

import asyncio
import json
import time

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import archive, blobs, evidence, report, run_checks
from gleitzeit.core.sharding import default_sharding as sh

pytestmark = pytest.mark.redis
RUN = "run-finish-off-loop"
STRETCH_S = 0.3
TURN_S = 0.1          # the longest the loop may go without a turn meanwhile


def _spin(seconds):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        pass


async def _finished_run(r, run=RUN):
    big = await blobs.store_value(r, run, {"text": "x" * (blobs.THRESHOLD + 10)})
    tasks = [{"id": f"{run}-a", "key": "a", "dependencies": [], "params": {"value": 1},
              "protocol": "python/v1", "method": "python/execute"},
             {"id": f"{run}-b", "key": "b", "dependencies": [f"{run}-a"], "params": {"text": "${a.text}"},
              "protocol": "python/v1", "method": "python/execute"}]
    await r.hset(sh.get_workflow_key("data", run), "workflow", json.dumps({"name": "off-loop", "tasks": tasks}))
    await r.hset(sh.get_workflow_key("state", run), mapping={
        "status": "completed", "name": "off-loop", "finish_generation": "1", "completed_at": "2026-12-22T00:00:00"})
    await r.hset(sh.get_task_key(f"{run}-a", run), mapping={"status": "completed", "result": json.dumps(big)})
    await r.hset(sh.get_task_key(f"{run}-b", run), mapping={"status": "completed", "result": json.dumps({"n": 2})})


async def _longest_stretch(work):
    stamps, done = [], [False]

    async def heartbeat():
        while not done[0]:
            stamps.append(time.perf_counter())
            await asyncio.sleep(0.001)
    beat = asyncio.ensure_future(heartbeat())
    await asyncio.sleep(0.01)
    start = time.perf_counter()
    result = await work
    end = time.perf_counter()
    done[0] = True
    await beat
    marks = [start] + [s for s in stamps if start <= s <= end] + [end]
    return result, max(b - a for a, b in zip(marks, marks[1:]))


def test_sealing_a_run_leaves_the_loop_free_and_the_seal_verifies(monkeypatch):
    real = evidence.records_of

    async def slow(manifest, *a, **kw):
        _spin(STRETCH_S)
        return await real(manifest, *a, **kw)
    monkeypatch.setattr(evidence, "records_of", slow)

    async def main():
        r = aioredis.from_url(REDIS_URL, db=TEST_DB)
        await r.flushdb()
        try:
            await _finished_run(r)
            outcome, stretch = await _longest_stretch(evidence.seal(r, RUN))
            monkeypatch.setattr(evidence, "records_of", real)
            checked = await evidence.verify(await archive.build_manifest(r, RUN, events=False), live=r)
            return outcome, stretch, checked
        finally:
            await r.flushdb()
            await r.aclose()
    outcome, stretch, checked = asyncio.run(main())
    assert outcome["outcome"] == "sealed"
    assert checked["verified"] is True and checked["changed"] == []
    assert stretch < TURN_S, f"the loop went {stretch * 1000:.0f} ms without a turn while the run was sealed"


def test_computing_a_runs_checks_leaves_the_loop_free(monkeypatch):
    real = report.build_report

    async def slow(manifest, *a, **kw):
        _spin(STRETCH_S)
        return await real(manifest, *a, **kw)
    monkeypatch.setattr(report, "build_report", slow)

    async def main():
        r = aioredis.from_url(REDIS_URL, db=TEST_DB)
        await r.flushdb()
        try:
            await _finished_run(r)
            counts, stretch = await _longest_stretch(run_checks.record(r, RUN))
            return counts, stretch, await r.hget(sh.get_workflow_key("state", RUN), "checks")
        finally:
            await r.flushdb()
            await r.aclose()
    counts, stretch, stored = asyncio.run(main())
    assert stored is not None and json.loads(stored) == counts
    assert stretch < TURN_S, f"the loop went {stretch * 1000:.0f} ms without a turn while the checks were computed"


def test_a_seal_cancelled_while_it_computes_commits_nothing_and_its_computation_ends(monkeypatch):
    """Cancelling the job that waits for the computation (a worker stopping) commits no seal, gives
    its place back, and the computation in the thread still comes to an end by itself."""
    real = evidence.records_of
    ended = []

    async def slow(manifest, *a, **kw):
        _spin(STRETCH_S)
        out = await real(manifest, *a, **kw)
        ended.append(time.perf_counter())
        return out
    monkeypatch.setattr(evidence, "records_of", slow)

    async def main():
        r = aioredis.from_url(REDIS_URL, db=TEST_DB)
        await r.flushdb()
        try:
            await _finished_run(r)
            job = asyncio.ensure_future(evidence.seal_when_settled(r, RUN, timeout=5))
            await asyncio.sleep(0.1)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            for _ in range(40):                              # the computation finishes on its own
                if ended:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            state = await r.hgetall(sh.get_workflow_key("state", RUN))
            return state, evidence.finalising().locked()
        finally:
            await r.flushdb()
            await r.aclose()
    state, locked = asyncio.run(main())
    assert ended, "the computation in the thread did not come to an end"
    assert b"evidence_seal" not in state and b"sealed_generation" not in state
    assert locked is False


def test_a_cancelled_computation_keeps_its_place_until_its_thread_has_ended(monkeypatch):
    """At most one run's manifest is computed on at a time: a job cancelled while its computation
    runs in the thread gives its place back only once that computation has ended, so the next job
    does not start a second one beside it."""
    real = evidence.records_of
    spans = {}

    async def slow(manifest, *a, **kw):
        wf = manifest["workflow_id"]
        spans[wf] = [time.perf_counter()]
        _spin(STRETCH_S)
        out = await real(manifest, *a, **kw)
        spans[wf].append(time.perf_counter())
        return out
    monkeypatch.setattr(evidence, "records_of", slow)
    other = RUN + "-next"

    async def main():
        r = aioredis.from_url(REDIS_URL, db=TEST_DB)
        await r.flushdb()
        try:
            await _finished_run(r)
            await _finished_run(r, other)                        # a second finished run, the same shape
            first = asyncio.ensure_future(evidence.seal_when_settled(r, RUN, timeout=5))
            await asyncio.sleep(0.1)                             # its computation is running now
            first.cancel()
            second = asyncio.ensure_future(evidence.seal_when_settled(r, other, timeout=5))
            with pytest.raises(asyncio.CancelledError):
                await first
            return await asyncio.wait_for(second, 10)
        finally:
            await r.flushdb()
            await r.aclose()
    outcome = asyncio.run(main())
    assert outcome["outcome"] == "sealed"
    assert RUN in spans and other in spans and len(spans[RUN]) == 2
    assert spans[other][0] >= spans[RUN][1], (
        "a second computation started while the cancelled one was still running in its thread")
