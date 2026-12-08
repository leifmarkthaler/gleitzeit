"""Pausing a run (core/pause.py): no new task starts until it is resumed;
running tasks finish; timers run on and signals are received."""

import asyncio
import json
import time
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, TEST_DB
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.pause import PauseError, is_paused, park, pause_run, resume_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker
from test_e2e import finish, py, sig


# ---------------------------------------------------------------- the scripts, on Redis


@pytest.fixture
async def env():
    client = aioredis.from_url(f"redis://localhost:6379/{TEST_DB}")      # not the server's database
    wf = f"workflow-pausetest-{uuid.uuid4().hex[:10]}"
    await client.hset(sh.get_workflow_key("state", wf).encode(),
                      mapping={b"status": b"running", b"pending_tasks": 1, b"running_tasks": 0})
    yield client, wf
    stream = sh.get_stream_key("task:ready", wf).encode()
    mine = [e[0] for e in await client.xrange(stream) if e[1].get(b"workflow_id") == wf.encode()]
    if mine:
        await client.xdel(stream, *mine)             # the stream is the shard's - only our entries
    resume = sh.get_stream_key("workflow:resume", wf).encode()
    mine = [e[0] for e in await client.xrange(resume) if e[1].get(b"workflow_id") == wf.encode()]
    if mine:
        await client.xdel(resume, *mine)
    shard = sh.get_shard(wf)
    await client.delete(*[sh.get_workflow_key(k, wf).encode() for k in ("state", "tasks:running", "paused:parked")])
    for status in ("running", "paused"):
        await client.zrem(f"{{shard:{shard}}}:workflows:by_status:{status}".encode(), wf.encode())
    await client.aclose()


async def ready(client, wf):
    return [e[1] for e in await client.xrange(sh.get_stream_key("task:ready", wf).encode())
            if e[1].get(b"workflow_id") == wf.encode()]


def worker(client):
    w = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-pausetest", consumer_group="g"))
    w.redis = client
    w.event_store = AsyncMock()
    return w


@pytest.mark.asyncio
async def test_a_paused_run_sends_nothing_and_resume_lets_it(env, monkeypatch):
    client, wf = env
    monkeypatch.setattr("gleitzeit.core.pause._record", AsyncMock())
    dep = worker(client)
    assert await pause_run(client, wf, by="leif", reason="look at the first results")
    assert not await pause_run(client, wf)                            # paused already
    state = await client.hgetall(sh.get_workflow_key("state", wf).encode())
    assert state[b"status"] == b"paused" and state[b"paused_by"] == b"leif"
    assert state[b"paused_reason"] == b"look at the first results"

    task = {"id": "t-1", "params": {}}
    assert not await dep._send(wf, "t-1", task, counter=b"running_tasks", from_pending=True)
    assert await ready(client, wf) == []
    assert not await client.sismember(sh.get_workflow_key("tasks:running", wf).encode(), b"t-1")   # not claimed
    assert int(await client.hget(sh.get_workflow_key("state", wf).encode(), b"pending_tasks")) == 1

    assert await resume_run(client, wf, by="leif") == 0
    state = await client.hgetall(sh.get_workflow_key("state", wf).encode())
    assert state[b"status"] == b"running" and b"paused_at" not in state and state[b"resumed_by"] == b"leif"
    resumes = await client.xrange(sh.get_stream_key("workflow:resume", wf).encode())
    assert any(e[1].get(b"kind") == b"unpause" and e[1][b"workflow_id"] == wf.encode() for e in resumes)
    assert await dep._send(wf, "t-1", task, counter=b"running_tasks", from_pending=True)
    assert len(await ready(client, wf)) == 1


@pytest.mark.asyncio
async def test_a_task_picked_up_while_paused_is_parked_and_sent_again(env, monkeypatch):
    client, wf = env
    monkeypatch.setattr("gleitzeit.core.pause._record", AsyncMock())
    message = {"workflow_id": wf, "task_id": "t-2", "task": json.dumps({"id": "t-2", "params": {"x": "ü"}}),
               "timestamp": "2026-12-08T20:00:00"}
    assert not await park(client, wf, "t-2", message)                 # not paused: run it
    await pause_run(client, wf)
    assert await park(client, wf, "t-2", message)
    assert await park(client, wf, "t-2", message)                     # picked up twice: parked once
    assert await resume_run(client, wf) == 1
    sent = await ready(client, wf)
    assert len(sent) == 1 and {k.decode(): v.decode() for k, v in sent[0].items()} == message
    assert not await client.exists(sh.get_workflow_key("paused:parked", wf).encode())


@pytest.mark.asyncio
async def test_what_cannot_be_paused_or_resumed(env, monkeypatch):
    client, wf = env
    monkeypatch.setattr("gleitzeit.core.pause._record", AsyncMock())
    with pytest.raises(PauseError, match="not paused"):
        await resume_run(client, wf)
    await client.hset(sh.get_workflow_key("state", wf).encode(), b"status", b"completed")
    with pytest.raises(PauseError, match="running run"):
        await pause_run(client, wf)
    with pytest.raises(LookupError):
        await pause_run(client, f"{wf}-nope")
    assert not await is_paused(client, wf)


# ---------------------------------------------------------------- end to end, through the server

pytest_api = pytest.mark.api


async def wait_for(check, timeout=30):
    for _ in range(int(timeout * 4)):
        value = await check()
        if value:
            return value
        await asyncio.sleep(0.25)
    raise AssertionError("timed out")


async def task_status(c, wf, name):
    for t in await c.get_workflow_tasks(wf):
        t = t if isinstance(t, dict) else t.__dict__
        if t.get("name") == name:
            return t.get("status")
    return None


@pytest_api
@pytest.mark.asyncio
async def test_pause_lets_the_running_task_finish_and_starts_nothing_until_resumed():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "pause-e2e", "tasks": [
            py("first", "import time; time.sleep(3); result = 1"),
            {"name": "second", "type": "python", "depends_on": ["first"],
             "params": {"code": "result = inputs['first'] + 1", "inputs": {"first": "${first}"}}},
        ]})).workflow_id
        await wait_for(lambda: _is(c, wf, "first", "running"))
        paused = await c.pause_workflow(wf, reason="check first", by="test")
        assert paused["changed"]
        await wait_for(lambda: _is(c, wf, "first", "completed"))
        await asyncio.sleep(3)                                     # time enough for second to have started
        assert await task_status(c, wf, "second") in (None, "pending")
        assert getattr(await c.get_workflow_status(wf), "status", None) == "paused"
        await c.resume_workflow(wf, by="test")
        status, tasks = await finish(c, wf, timeout=30)
        events = await c._request("GET", f"/workflows/{wf}/events", params={"limit": 200})
    assert status == "completed" and tasks["second"]["result"] == 2
    kinds = [e.get("event_type") or e.get("type") for e in (events if isinstance(events, list) else events.get("events", []))]
    assert "workflow:paused" in kinds and "workflow:resumed" in kinds


async def _is(c, wf, name, status):
    return await task_status(c, wf, name) == status


@pytest_api
@pytest.mark.asyncio
async def test_a_signal_during_the_pause_is_kept_and_what_follows_waits():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "pause-signal", "tasks": [
            sig("approval", "signal/wait", signal_name="approved", timeout=60),
            py("after", "result = 'done'", deps=["approval"]),
        ]})).workflow_id
        await wait_for(lambda: _is(c, wf, "approval", "waiting"))
        await c.pause_workflow(wf)
        await c.send_signal(wf, "approved", {"ok": True}, sender="test")
        await wait_for(lambda: _is(c, wf, "approval", "completed"))       # the wait ends while paused
        await asyncio.sleep(2)
        assert await task_status(c, wf, "after") in (None, "pending")
        await c.resume_workflow(wf)
        status, tasks = await finish(c, wf, timeout=30)
    assert status == "completed" and tasks["after"]["result"] == "done"


@pytest_api
@pytest.mark.asyncio
async def test_a_paused_run_can_be_cancelled_and_a_finished_one_not_paused():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "pause-cancel", "tasks": [
            py("first", "import time; time.sleep(2); result = 1"),
            py("second", "result = 2", deps=["first"]),
        ]})).workflow_id
        await wait_for(lambda: _is(c, wf, "first", "running"))
        await c.pause_workflow(wf)
        await c.cancel_workflow(wf)
        status, _ = await finish(c, wf, timeout=30)
        assert status == "cancelled"
        with pytest.raises(Exception, match="409|running run"):
            await c.pause_workflow(wf)


@pytest.mark.asyncio
async def test_the_execution_worker_parks_instead_of_running(env, monkeypatch):
    """A task sent before the pause and picked up after it is parked, not run."""
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
    client, wf = env
    monkeypatch.setattr("gleitzeit.core.pause._record", AsyncMock())
    w = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="exec-pausetest", consumer_group="g"))
    w.redis = client
    w.event_store = AsyncMock()
    w.log_worker_info = AsyncMock()
    w.handlers = {}                                   # would fail the task if it got that far
    await pause_run(client, wf)
    data = {"workflow_id": wf, "task_id": "t-3", "task": json.dumps({"id": "t-3", "protocol": "python/v1",
                                                                     "method": "python/execute", "params": {}}),
            "timestamp": "2026-12-08T20:00:00"}
    assert await w.process_message("task:ready", "1-0", data)          # ACKed
    assert await client.hexists(sh.get_workflow_key("paused:parked", wf).encode(), b"t-3")
    assert await client.hget(sh.get_task_key("t-3", wf).encode(), b"status") is None    # not run, not failed
    assert await resume_run(client, wf) == 1 and len(await ready(client, wf)) == 1
