"""A signal/send task's signals go out once - also when the task runs again.

The signals are delivered before the task's status is written (task execution
worker, emit_task_completed): a worker that died in between left the task
running, recovery ran it again, and every signal went out a second time - a
waiting run could be released twice, an approval counted twice. Delivery is
now idempotent per (sending run, task) and target: the mark and the stream
entry are one Lua script (core/signals.py)."""

import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import TEST_DB, TEST_REDIS_URL, open_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.signals import SIGNALS_ANNOUNCED, deliver, sent_key
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker


@pytest.fixture
async def env():
    client = aioredis.from_url(TEST_REDIS_URL)      # not the server's database
    sender = f"workflow-sigonce-{uuid.uuid4().hex[:10]}"
    target = f"workflow-sigonce-{uuid.uuid4().hex[:10]}"
    await open_run(client, sender, target)          # a signal reaches a run that exists (core/run_guard.py)
    yield client, sender, target
    keys = [sh.get_workflow_key(k, w).encode() for w in (sender, target) for k in ("signals", "state")]
    keys += [k async for k in client.scan_iter(match=f"*signal:sent:{sender}*".encode())]
    keys += [f"signal:registry:{w}:approved".encode() for w in (sender, target)]
    await client.delete(*keys)
    await client.srem(SIGNALS_ANNOUNCED, *[f"signal:registry:{w}:approved" for w in (sender, target)])
    await client.aclose()


async def entries(client, wf):
    return await client.xrange(sh.get_workflow_key("signals", wf).encode())


@pytest.mark.asyncio
async def test_delivery_with_a_key_happens_once(env):
    client, sender, target = env
    first = await deliver(client, target, "approved", {"by": "a"}, sender=sender, once=f"{sender}:t-1")
    second = await deliver(client, target, "approved", {"by": "a"}, sender=sender, once=f"{sender}:t-1")
    assert first and second is None
    assert len(await entries(client, target)) == 1
    # the mark names the entry, lives in the target's hash slot, and expires
    mark = sent_key(target, f"{sender}:t-1")
    assert mark.startswith(sh.get_workflow_key("x", target).split(":", 1)[0])
    assert (await client.get(mark.encode())).decode() == first
    assert 0 < await client.ttl(mark.encode()) <= 7 * 24 * 3600
    # the registry entry is there (written again on the second delivery - idempotent)
    assert await client.exists(f"signal:registry:{target}:approved")


@pytest.mark.asyncio
async def test_other_tasks_and_signals_from_outside_are_not_deduplicated(env):
    client, sender, target = env
    await deliver(client, target, "approved", sender=sender, once=f"{sender}:t-1")
    await deliver(client, target, "approved", sender=sender, once=f"{sender}:t-2")     # another task
    await deliver(client, target, "approved", sender="")                               # a person, twice
    await deliver(client, target, "approved", sender="")
    assert len(await entries(client, target)) == 4


@pytest.mark.asyncio
async def test_a_task_that_runs_again_does_not_send_again(env):
    """The worker's path: the same signal/send task completing twice (as after a
    crash between sending and writing its status) sends each signal once."""
    client, sender, target = env
    worker = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="exec-test",
                                              consumer_group="g"))
    worker.redis = client
    worker.event_store = AsyncMock()
    for _ in range(2):
        await worker._emit_signal(sender_workflow_id=sender, signal_name="approved", payload={"ok": True},
                                  target_workflow=target, sender_task_id="notify")
        await worker._emit_signal(sender_workflow_id=sender, signal_name="approved", payload={"ok": True},
                                  target_workflow=sender, sender_task_id="notify")
    assert len(await entries(client, target)) == 1
    assert len(await entries(client, sender)) == 1
    sent_events = [c for c in worker.event_store.store_event.await_args_list
                   if c.kwargs.get("data", {}).get("signal_name") == "approved"]
    assert len(sent_events) == 2                        # one per target - the repeat records nothing


@pytest.mark.asyncio
async def test_a_crash_between_sending_and_completing_sends_once(env, monkeypatch):
    """The worker dies after the signals went out and before the task's status
    was written (the _COMPLETE script); the task runs again and completes - the
    waiting run gets the signal once."""
    from gleitzeit.core.models import TaskResult, TaskStatus
    from gleitzeit.workers import task_execution_worker as tew
    client, sender, target = env
    worker = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="exec-crash",
                                              consumer_group="g"))
    worker.redis = client
    worker.event_store = AsyncMock()
    result = TaskResult(task_id="notify", workflow_id=sender, status=TaskStatus.COMPLETED,
                        result={"sent": True},
                        metadata={"emit_signal": True, "signal_action": "send", "signal_name": "approved",
                                  "payload": {"ok": True}, "target_workflows": [target]})
    real_eval = client.eval

    async def dies_on_complete(script, *args):
        if script == tew._COMPLETE:
            raise ConnectionError("the worker died here")
        return await real_eval(script, *args)
    monkeypatch.setattr(client, "eval", dies_on_complete)
    with pytest.raises(ConnectionError):
        await worker.emit_task_completed("notify", sender, result)
    assert len(await entries(client, target)) == 1           # the signal went out before the crash

    monkeypatch.setattr(client, "eval", real_eval)            # the task runs again, on another worker
    await worker.emit_task_completed("notify", sender, result)
    assert len(await entries(client, target)) == 1           # not twice
    assert (await client.hget(sh.get_task_key("notify", sender).encode(), b"status")) == b"completed"
    await client.delete(sh.get_task_key("notify", sender).encode())
    stream = sh.get_stream_key("task:completed", sender).encode()
    mine = [e[0] for e in await client.xrange(stream) if e[1].get(b"workflow_id") == sender.encode()]
    if mine:
        await client.xdel(stream, *mine)
