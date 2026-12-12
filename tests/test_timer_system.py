"""
Timers against real Redis: the due index, firing exactly once, retries.

Regression: the TimerWorker SCANned the whole keyspace 16 times a second (once
per shard) - two idle timer workers used ~30% CPU each and Redis ran ~15,000
SCAN calls/s with no timer at all. Timers are now indexed by wake time.

The tests use Redis database 15: a running `gleitzeit serve` (database 0) would
otherwise fire the test timers itself. Stream writes are recorded, not sent.
"""

import asyncio
import json
import time
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB, open_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.timers import due_index_key, index_existing_timers, schedule_timer
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.timer_worker import TimerWorker

pytestmark = pytest.mark.redis


@pytest.fixture
async def env():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)   # not the database `serve` uses
    wf = f"workflow-timertest-{uuid.uuid4().hex[:10]}"
    await open_run(client, wf)                          # timers fire for runs that exist (core/run_guard.py)
    shard = sh.get_shard(wf)
    index = due_index_key(shard).encode()
    tasks = []

    async def timer(task_id, wake_in, timer_type="sleep", status="scheduled", **extra):
        tasks.append(task_id)
        await client.hset(sh.get_task_key(task_id, wf).encode(), mapping={"status": status})
        wake = time.time() + wake_in
        await schedule_timer(client, wf, task_id, wake, {
            b"workflow_id": wf.encode(), b"task_id": task_id.encode(), b"shard": str(shard).encode(),
            b"wake_time": str(wake).encode(), b"timer_type": timer_type.encode(),
            **{k.encode(): v.encode() for k, v in extra.items()},
        })
        return sh.get_timer_key("metadata", wf, task_id).encode()

    async def worker(name="timer-t1"):
        w = TimerWorker(WorkerConfig(worker_type="timer", worker_id=name, consumer_group="g"))
        w.redis = client
        await w.on_initialize()
        w.event_store = AsyncMock()
        w.log_worker_error = AsyncMock()
        return w

    yield client, wf, index, timer, worker
    for t in tasks:
        key = sh.get_timer_key("metadata", wf, t).encode()
        await client.zrem(index, key)
        await client.delete(key, sh.get_task_key(t, wf).encode())
    await client.delete(sh.get_timer_key("pending", wf).encode(), sh.get_workflow_key("state", wf).encode())
    for stream in ("task:completed", "task:ready"):          # our entries of the shard's streams
        key = sh.get_stream_key(stream, wf).encode()
        mine = [e[0] for e in await client.xrange(key) if e[1].get(b"workflow_id") == wf.encode()]
        if mine:
            await client.xdel(key, *mine)
    await client.aclose()


async def sent(client, stream, wf):
    """The entries this run's timers wrote to a stream of its shard."""
    return [e[1] for e in await client.xrange(sh.get_stream_key(stream, wf).encode())
            if e[1].get(b"workflow_id") == wf.encode()]


async def test_schedule_indexes_by_wake_time(env):
    client, wf, index, timer, _ = env
    key = await timer("t1", 30)
    score = await client.zscore(index, key)
    assert score == pytest.approx(time.time() + 30, abs=2)
    assert await client.sismember(sh.get_timer_key("pending", wf), "t1")


async def test_due_timer_fires_once_with_two_workers(env):
    client, wf, index, timer, worker = env
    key = await timer("t1", -1)
    w1, w2 = await worker("timer-t1"), await worker("timer-t2")

    await asyncio.gather(w1._scan_all_shards_for_expired_timers(time.time()),
                         w2._scan_all_shards_for_expired_timers(time.time()))

    completions = [m for m in await sent(client, "task:completed", wf) if m[b"workflow_id"] == wf.encode()]
    assert len(completions) == 1
    assert await client.hget(sh.get_task_key("t1", wf).encode(), b"status") == b"completed"
    assert not await client.exists(key) and await client.zscore(index, key) is None


async def test_future_timer_waits(env):
    client, wf, index, timer, worker = env
    key = await timer("t1", 60)
    await (await worker())._scan_all_shards_for_expired_timers(time.time())
    assert await client.exists(key) and await client.zscore(index, key) is not None
    assert not await sent(client, "task:completed", wf)


async def test_retry_timer_requeues_the_failed_payload(env):
    client, wf, index, timer, worker = env
    await client.hset(sh.get_workflow_key("state", wf).encode(), mapping={"status": "running"})
    payload = json.dumps({"id": "t1", "params": {"inputs": {"a": 1}}})
    await timer("t1", -1, timer_type="retry", task_payload=payload)

    await (await worker())._scan_all_shards_for_expired_timers(time.time())

    # re-queued by a Lua script (status and message together) - in the stream
    # itself, not through client.xadd (test database, not serve's)
    stream = sh.get_stream_key("task:ready", wf).encode()
    ready = [e for e in await client.xrange(stream) if e[1][b"workflow_id"] == wf.encode()]
    await client.xdel(stream, *[e[0] for e in ready]) if ready else None
    assert len(ready) == 1 and ready[0][1][b"task"] == payload.encode()
    assert await client.hget(sh.get_task_key("t1", wf).encode(), b"status") == b"pending"


async def test_a_retry_of_a_task_that_completed_meanwhile_is_dropped(env):
    """It ran twice (a redelivery, a lost-task retry) and the other run
    finished: its completion stands - the retry used to set it back to
    pending and run it again."""
    client, wf, index, timer, worker = env
    await client.hset(sh.get_workflow_key("state", wf).encode(), mapping={"status": "running"})
    await timer("t1", -1, timer_type="retry", task_payload=json.dumps({"id": "t1"}))
    await client.hset(sh.get_task_key("t1", wf).encode(), b"status", b"completed")

    await (await worker())._scan_all_shards_for_expired_timers(time.time())

    stream = sh.get_stream_key("task:ready", wf).encode()
    assert not [e for e in await client.xrange(stream) if e[1][b"workflow_id"] == wf.encode()]
    assert await client.hget(sh.get_task_key("t1", wf).encode(), b"status") == b"completed"


async def test_stale_and_rescheduled_index_entries_are_repaired(env):
    client, wf, index, timer, worker = env
    stale = sh.get_timer_key("metadata", wf, "gone").encode()
    await client.zadd(index, {stale: time.time() - 5})          # metadata already removed
    moved = await timer("t1", 60)
    await client.zadd(index, {moved: time.time() - 5})          # index says due, metadata says later

    await (await worker())._scan_all_shards_for_expired_timers(time.time())

    assert await client.zscore(index, stale) is None
    assert await client.zscore(index, moved) == pytest.approx(time.time() + 60, abs=2)
    assert not await sent(client, "task:completed", wf)


async def test_failed_firing_is_rearmed(env, monkeypatch):
    client, wf, index, timer, worker = env
    key = await timer("t1", -1)
    w = await worker()
    monkeypatch.setattr(w, "_fire_timer", AsyncMock(side_effect=RuntimeError("redis hiccup")))

    await w._scan_all_shards_for_expired_timers(time.time())

    assert await client.hget(key, b"fire_attempts") == b"1"
    assert await client.zscore(index, key) is not None          # tried again on the next scan


async def test_timers_from_before_the_index_are_picked_up(env):
    client, wf, index, timer, worker = env
    key = await timer("t1", -1)
    await client.zrem(index, key)                               # as stored by 0.0.7

    assert await index_existing_timers(client) >= 1
    assert await client.zscore(index, key) is not None


async def test_scan_does_not_walk_the_keyspace(env, monkeypatch):
    client, wf, index, timer, worker = env
    await timer("t1", -1)
    w = await worker()
    scan = AsyncMock(side_effect=AssertionError("SCAN used"))
    monkeypatch.setattr(client, "scan", scan)
    monkeypatch.setattr(client, "scan_iter", scan)

    await w._scan_all_shards_for_expired_timers(time.time())

    assert scan.call_count == 0
    assert [m for m in await sent(client, "task:completed", wf) if m[b"workflow_id"] == wf.encode()]
