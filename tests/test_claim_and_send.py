"""Claiming a task, counting it and sending it to task:ready are one Lua script
(workers/dependency_worker.py `_send`): claimed first and sent later, a worker
that died in between left the task claimed and never sent - the run waited,
then failed as a zombie. Two callers may prepare the same task; one sends it."""

import json
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import TEST_DB
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker


@pytest.fixture
async def env():
    client = aioredis.from_url(f"redis://localhost:6379/{TEST_DB}")      # not the server's database
    worker = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-test", consumer_group="g"))
    worker.redis = client
    worker.event_store = AsyncMock()
    wf = f"workflow-claimtest-{uuid.uuid4().hex[:10]}"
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
