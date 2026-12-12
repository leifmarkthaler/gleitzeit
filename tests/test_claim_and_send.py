"""Claiming a task, counting it and sending it to task:ready are one Lua script
(workers/dependency_worker.py `_send`): claimed first and sent later, a worker
that died in between left the task claimed and never sent - the run waited,
then failed as a zombie. Two callers may prepare the same task; one sends it."""

import json
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import TEST_DB, TEST_REDIS_URL, open_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker


@pytest.fixture
async def env():
    client = aioredis.from_url(TEST_REDIS_URL)      # not the server's database
    worker = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-test", consumer_group="g"))
    worker.redis = client
    worker.event_store = AsyncMock()
    wf = f"workflow-claimtest-{uuid.uuid4().hex[:10]}"
    await open_run(client, wf)                      # writes need the run (core/run_guard.py)
    yield worker, client, wf
    stream = sh.get_stream_key("task:ready", wf).encode()
    mine = [e[0] for e in await client.xrange(stream) if e[1].get(b"workflow_id") == wf.encode()]
    if mine:
        await client.xdel(stream, *mine)            # the stream is the shard's - only our entries
    await client.delete(sh.get_workflow_key("tasks:running", wf).encode(), sh.get_workflow_key("state", wf).encode())
    await client.aclose()


def ready(client, wf):
    async def read():
        return [e[1] for e in await client.xrange(sh.get_stream_key("task:ready", wf).encode())
                if e[1][b"workflow_id"] == wf.encode()]
    return read()


@pytest.mark.asyncio
async def test_claimed_counted_and_sent_together_and_once(env):
    worker, client, wf = env
    state = sh.get_workflow_key("state", wf).encode()
    await client.hset(state, mapping={b"pending_tasks": 1, b"running_tasks": 0})
    task = {"id": "t-1", "params": {"x": 1}}

    first = await worker._send(wf, "t-1", task, counter=b"running_tasks", from_pending=True)
    second = await worker._send(wf, "t-1", task, counter=b"running_tasks", from_pending=True)  # a second caller

    assert (first, second) == (True, False)
    sent = await ready(client, wf)
    assert len(sent) == 1 and json.loads(sent[0][b"task"]) == task
    assert await client.sismember(sh.get_workflow_key("tasks:running", wf).encode(), b"t-1")
    counts = await client.hmget(state, b"pending_tasks", b"running_tasks")
    assert [int(v) for v in counts] == [0, 1]                     # counted once


@pytest.mark.asyncio
async def test_admit_checks_but_does_not_claim(env):
    worker, client, wf = env
    worker._check_validation_dependencies = AsyncMock(return_value="ok")
    assert await worker._admit(wf, "t-1", [], {}) is True
    assert await worker._admit(wf, "t-1", [], {}) is True          # not claimed by checking
    assert not await client.sismember(sh.get_workflow_key("tasks:running", wf).encode(), b"t-1")
    await worker._send(wf, "t-1", {"id": "t-1"})
    assert await worker._admit(wf, "t-1", [], {}) is False         # sent: no longer admitted


# ---------------------------------------------------------------- once-guards with a holder

@pytest.mark.asyncio
async def test_a_guard_whose_holder_died_is_taken_over(env, monkeypatch):
    """A map's guard is set before its instances are committed; a worker that
    died in between left the guard and no instances - every later decision
    read "another worker is expanding it" and the run waited forever."""
    import gleitzeit.workers.dependency_worker as dw
    worker, client, wf = env
    guard = sh.get_workflow_key("tasks:expanded", wf).encode()
    holders = sh.get_workflow_key("tasks:expanded:holders", wf).encode()
    ran = []

    async def work():
        ran.append(1)
        return "done"

    try:
        # our own previous process (same worker id, another boot) died at it
        await client.sadd(guard, b"map-1")
        await client.hset(holders, b"map-1", f"{worker.config.worker_id}|old-boot".encode())
        assert await worker._once(wf, "tasks:expanded", "map-1", work) == "done"
        assert not await client.hexists(holders, b"map-1")          # done: nobody holds it
        assert await worker._once(wf, "tasks:expanded", "map-1", work) is None   # and done stays done

        # another worker, alive: it is at it - leave it
        await client.sadd(guard, b"map-2")
        await client.hset(holders, b"map-2", b"dependency-9@elsewhere|b")
        monkeypatch.setattr(dw, "is_alive", AsyncMock(return_value=True))
        assert await worker._once(wf, "tasks:expanded", "map-2", work) is None

        # the same worker, gone (no heartbeat): taken over
        monkeypatch.setattr(dw, "is_alive", AsyncMock(return_value=False))
        assert await worker._once(wf, "tasks:expanded", "map-2", work) == "done"
        assert len(ran) == 2
    finally:
        await client.delete(guard, holders)


@pytest.mark.asyncio
async def test_a_failing_guarded_work_releases_guard_and_holder(env):
    worker, client, wf = env
    guard = sh.get_workflow_key("tasks:collected", wf).encode()
    holders = sh.get_workflow_key("tasks:collected:holders", wf).encode()

    async def boom():
        raise RuntimeError("x")

    try:
        with pytest.raises(RuntimeError):
            await worker._once(wf, "tasks:collected", "c-1", boom)
        assert not await client.sismember(guard, b"c-1") and not await client.hexists(holders, b"c-1")
    finally:
        await client.delete(guard, holders)
