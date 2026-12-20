"""Required reuse at dispatch: a protected task is reused or refused - it is never sent to a handler.

The one place a task goes to task:ready from the DependencyWorker is `_send`: the start of a run, a
dependency's completion, the repair sweep after a pause or a redelivery, and a resume of a failed run
all reach it. These tests drive `_send` directly against a test database: a protected task whose
reuse fails for any reason - the original gone, its input or handler defaults or files different,
a value not readable, its input not resolved - is failed with that reason, counted once, and nothing
reaches task:ready; a paused run leaves it pending; a task that is not protected is sent as before.
"""

import json
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import required_reuse
from gleitzeit.core.replay import plan_key
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker

pytestmark = pytest.mark.redis


@pytest.fixture
async def env():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)          # not the server's database
    worker = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-rr-test", consumer_group="g"))
    worker.redis = client
    worker.event_store = AsyncMock()
    wf = f"workflow-rrtest-{uuid.uuid4().hex[:10]}"
    state = sh.get_workflow_key("state", wf).encode()
    await client.hset(state, mapping={b"pending_tasks": 1, b"running_tasks": 0, b"status": b"running"})
    names, digest, marker = required_reuse.stored(["choice_model#1", "load"])
    await client.hset(plan_key(wf), mapping={b"replay_of": f"workflow-gone-{uuid.uuid4().hex[:6]}".encode(),
                                             b"check": b"[]", b"forced": b"[]",
                                             b"require_reuse": names, b"require_reuse_sha256": digest})
    await client.set(required_reuse.marker_key(wf), marker)
    yield worker, client, wf
    for name in ("task:ready", "task:permanently_failed"):
        stream = sh.get_stream_key(name, wf).encode()
        mine = [e[0] for e in await client.xrange(stream) if e[1].get(b"workflow_id") == wf.encode()]
        if mine:
            await client.xdel(stream, *mine)
    for t in ("t-1", "t-2"):
        await client.delete(sh.get_task_key(t, wf).encode())
    await client.delete(state, plan_key(wf), required_reuse.marker_key(wf), *[sh.get_workflow_key(k, wf).encode()
                                               for k in ("tasks:running", "tasks:failed")])
    await client.aclose()


async def _entries(client, wf, stream):
    return [e[1] for e in await client.xrange(sh.get_stream_key(stream, wf).encode())
            if e[1].get(b"workflow_id") == wf.encode()]


def _task(key, **extra):
    return {"id": "t-1", "key": key, "protocol": "llm/v1", "method": "llm/generate", "params": {"prompt": "p"},
            **extra}


async def _record(client, wf, task_id="t-1"):
    return {k.decode(): v.decode() for k, v in (await client.hgetall(sh.get_task_key(task_id, wf).encode())).items()}


@pytest.mark.asyncio
async def test_a_protected_task_whose_original_is_gone_is_refused_not_sent(env):
    worker, client, wf = env
    sent = await worker._send(wf, "t-1", _task("choice_model#1"), counter=b"running_tasks", from_pending=True)
    assert sent is False
    assert await _entries(client, wf, "task:ready") == []
    (failed,) = await _entries(client, wf, "task:permanently_failed")
    assert failed[b"task_id"] == b"t-1"
    record = await _record(client, wf)
    assert record["status"] == "failed"
    assert record["required_reuse"] == "refused"
    assert record["replay_decision"] == "refused: the original is gone"
    assert "required reuse" in record["error"].lower() and "the original is gone" in record["error"]
    assert await client.sismember(sh.get_workflow_key("tasks:failed", wf).encode(), b"t-1")
    counts = await client.hmget(sh.get_workflow_key("state", wf).encode(), b"pending_tasks", b"running_tasks")
    assert [int(v) for v in counts] == [0, 1]          # counted like a send; the failure handler takes it off


@pytest.mark.asyncio
@pytest.mark.parametrize("why", [
    "input differs at prompt",
    "the handler defaults differ: default_model",
    "the files it reads differ",
    "value sha256:0123456789abcdef is not available",
    "the original did not complete",
    "the original's input cannot be reconstructed",
])
async def test_every_reason_a_reuse_fails_refuses_the_protected_task(env, why):
    worker, client, wf = env
    worker._reuse_by_input = AsyncMock(return_value=why)
    assert await worker._send(wf, "t-1", _task("choice_model#1"), counter=b"running_tasks",
                              from_pending=True) is False
    assert await _entries(client, wf, "task:ready") == []
    record = await _record(client, wf)
    assert record["status"] == "failed" and record["replay_decision"] == f"refused: {why}"


@pytest.mark.asyncio
async def test_an_unresolved_input_refuses_without_trying_reuse(env):
    worker, client, wf = env
    worker._reuse_by_input = AsyncMock(return_value=True)
    task = _task("choice_model#1", unresolved=["${route.text}"])
    assert await worker._send(wf, "t-1", task, counter=b"running_tasks", from_pending=True) is False
    worker._reuse_by_input.assert_not_called()
    assert (await _record(client, wf))["replay_decision"].startswith("refused: its input could not be resolved")


@pytest.mark.asyncio
async def test_a_protected_task_that_can_be_reused_is_not_sent(env):
    worker, client, wf = env
    worker._reuse_by_input = AsyncMock(return_value=True)      # reused (completed by its own script)
    assert await worker._send(wf, "t-1", _task("load"), counter=b"running_tasks", from_pending=True) is False
    assert await _entries(client, wf, "task:ready") == []
    assert await _entries(client, wf, "task:permanently_failed") == []
    assert (await _record(client, wf)).get("status") is None


@pytest.mark.asyncio
async def test_a_refusal_is_made_and_counted_once(env):
    worker, client, wf = env
    for _ in range(2):                                         # two callers, or a redelivery
        await worker._send(wf, "t-1", _task("choice_model#1"), counter=b"running_tasks", from_pending=True)
    assert len(await _entries(client, wf, "task:permanently_failed")) == 1
    counts = await client.hmget(sh.get_workflow_key("state", wf).encode(), b"pending_tasks", b"running_tasks")
    assert [int(v) for v in counts] == [0, 1]


@pytest.mark.asyncio
async def test_a_paused_run_leaves_the_protected_task_pending(env):
    worker, client, wf = env
    await client.hset(sh.get_workflow_key("state", wf).encode(), b"paused_at", b"now")
    assert await worker._send(wf, "t-1", _task("choice_model#1"), counter=b"running_tasks",
                              from_pending=True) is False
    assert await _entries(client, wf, "task:permanently_failed") == []
    assert (await _record(client, wf)).get("status") is None   # the resume decides again
    assert not await client.sismember(sh.get_workflow_key("tasks:running", wf).encode(), b"t-1")


@pytest.mark.asyncio
async def test_a_task_that_is_not_protected_is_sent_as_before(env):
    worker, client, wf = env
    worker._reuse_by_input = AsyncMock(return_value="input differs at prompt")
    assert await worker._send(wf, "t-1", _task("choice_model#2"), counter=b"running_tasks",
                              from_pending=True) is True
    worker._reuse_by_input.assert_not_called()
    (ready,) = await _entries(client, wf, "task:ready")
    assert json.loads(ready[b"task"])["key"] == "choice_model#2"


@pytest.mark.asyncio
async def test_a_run_that_is_no_protected_replay_is_untouched(env):
    worker, client, wf = env
    await client.hdel(plan_key(wf), b"require_reuse", b"require_reuse_sha256")
    await client.delete(required_reuse.marker_key(wf))
    worker._reuse_by_input = AsyncMock(return_value="input differs at prompt")
    assert await worker._send(wf, "t-1", _task("choice_model#1"), counter=b"running_tasks",
                              from_pending=True) is True
    worker._reuse_by_input.assert_not_called()


@pytest.mark.asyncio
async def test_claim_only_calls_are_untouched(env):
    worker, client, wf = env
    assert await worker._send(wf, "t-1", None) is True          # claim only (no message): as before
    assert await _entries(client, wf, "task:permanently_failed") == []


# --------------------------------------------------------------------------- protection lost in flight

async def _drop_plan_names(client, wf):
    await client.hdel(plan_key(wf), b"require_reuse")


async def _unreadable_plan_names(client, wf):
    await client.hset(plan_key(wf), b"require_reuse", b"\xff not json")


async def _drop_digest(client, wf):
    await client.hdel(plan_key(wf), b"require_reuse_sha256")


async def _other_names(client, wf):
    await client.hset(plan_key(wf), b"require_reuse", json.dumps(["load"]).encode())


async def _drop_marker(client, wf):
    await client.delete(required_reuse.marker_key(wf))


async def _marker_of_another_type(client, wf):
    await client.delete(required_reuse.marker_key(wf))
    await client.hset(required_reuse.marker_key(wf), b"x", b"y")          # GET answers WRONGTYPE


async def _plan_gone(client, wf):
    await client.delete(plan_key(wf))


async def _digest_no_text(client, wf):
    await client.hset(plan_key(wf), b"require_reuse_sha256", bytes([255, 0, 234]))


FAULTS = [_drop_plan_names, _unreadable_plan_names, _drop_digest, _other_names, _drop_marker,
          _marker_of_another_type, _plan_gone, _digest_no_text]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", FAULTS, ids=[f.__name__.strip("_") for f in FAULTS])
@pytest.mark.parametrize("key", ["choice_model#1", "choice_model#2"])
async def test_a_requirement_that_cannot_be_verified_refuses_every_task(env, fault, key):
    """Missing, unreadable or inconsistent protection fails closed - the protected task and any
    other: the run cannot tell which tasks are protected."""
    worker, client, wf = env
    await fault(client, wf)
    worker._reuse_by_input = AsyncMock(return_value=True)
    assert await worker._send(wf, "t-1", _task(key), counter=b"running_tasks", from_pending=True) is False
    worker._reuse_by_input.assert_not_called()
    assert await _entries(client, wf, "task:ready") == []
    record = await _record(client, wf)
    assert record["status"] == "failed" and record["required_reuse"] == "refused"
    assert record["replay_decision"].startswith("refused: the replay's required reuse cannot be verified")


@pytest.mark.asyncio
async def test_protected_tasks_at_the_start_of_a_run_are_held_when_protection_is_unverifiable(env):
    worker, client, wf = env
    await _drop_marker(client, wf)
    names, problem = await worker._required_reuse(wf)
    assert (names, problem) == (set(), "missing its separate record")    # the refusal says "cannot be verified"
