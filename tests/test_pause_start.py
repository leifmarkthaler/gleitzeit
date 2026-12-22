"""A pause and an already dispatched task meet at the write that starts it.

Hold one worker's Redis request just before the script runs, or hold the
reply after it ran. In particular, another pause read before the write
would still leave the first interleaving possible.
"""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.api.routes import tasks, workflows
from gleitzeit.core import blobs, pause, run_graph
from gleitzeit.core.archive import delete_run
from gleitzeit.core.event_store import EventStore
from gleitzeit.core.events import EventType
from gleitzeit.core.fingerprint import fingerprint
from gleitzeit.core.models import TaskResult, TaskStatus
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import get_attempts
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker
from gleitzeit.workers.task_execution_worker import _START, TaskExecutionWorker

pytestmark = pytest.mark.redis
PROTOCOL = "count/v1"
DOCUMENT = {"lines": ["Grüße", "雪"]}


def params(document):
    return {"items": [{"label": "Zähler", "document": document}], "options": [False, 0, None]}


class Counter:
    def __init__(self, worker_id, calls):
        self.worker_id = worker_id
        self.handler_id = f"counter-{worker_id}"
        self.calls = calls

    def replay_defaults(self):
        return {}

    async def execute(self, task):
        self.calls.append((self.worker_id, task.workflow_id, task.id, task.params))
        lines = task.params["items"][0]["document"]["lines"]
        return TaskResult(task_id=task.id, workflow_id=task.workflow_id, handler_id=self.handler_id,
                          status=TaskStatus.COMPLETED, result={"count": len(lines)})


class Run:
    """One task, a consumer group of its own and the real execution worker's ACK path."""

    def __init__(self, redis):
        self.r = redis
        self.wf = f"workflow-{uuid.uuid4().hex}"
        self.tid = f"task-ü-{uuid.uuid4().hex}"
        self.group = self.wf
        self.state = sh.get_workflow_key("state", self.wf)
        self.parked = sh.get_workflow_key("paused:parked", self.wf)
        self.task = sh.get_task_key(self.tid, self.wf)
        self.ready = sh.get_stream_key("task:ready", self.wf)
        self.events = EventStore(redis)
        self.calls = []
        self.r.xack = Mock(wraps=redis.xack)
        self.acks = []

    async def entries(self, stream):
        return [(mid, fields) for mid, fields in await self.r.xrange(sh.get_stream_key(stream, self.wf))
                if fields.get(b"workflow_id") == self.wf.encode()]

    async def dispatch(self):
        # A real blob, small enough to show the full input on failure.
        with patch.object(blobs, "THRESHOLD", 1):
            self.ref = await blobs.store_value(self.r, self.wf, DOCUMENT)
        assert blobs.is_ref(self.ref)
        task = {"id": self.tid, "name": "count", "protocol": PROTOCOL, "method": "count/lines",
                "params": params(self.ref)}
        await self.r.hset(self.state, mapping={"status": "running", "pending_tasks": 1, "running_tasks": 0})
        await self.r.hset(sh.get_workflow_key("data", self.wf), "workflow", json.dumps({"tasks": [task]}))
        await run_graph.index_tasks(self.r, self.wf, [self.tid])
        await self.r.hset(b"{shard:0}:index:workflow_shards", self.wf, sh.get_shard(self.wf))
        await self.r.xgroup_create(self.ready, self.group, id="$", mkstream=True)
        dep = DependencyWorker(WorkerConfig("dependency", "sender", "senders"))
        dep.redis = self.r
        assert await dep._send(self.wf, self.tid, task, counter=b"running_tasks", from_pending=True)
        (_, self.original), = await self.entries("task:ready")
        assert json.loads(self.original[b"task"]) == task
        await self.assert_claimed()

    async def assert_claimed(self):
        assert await self.r.sismember(sh.get_workflow_key("tasks:running", self.wf), self.tid)
        assert await self.r.hmget(self.state, ["pending_tasks", "running_tasks"]) == [b"0", b"1"]

    async def deliver(self, worker_id="first", *, no_handler=False):
        with patch.object(TaskExecutionWorker, "_init_handlers"):
            worker = TaskExecutionWorker(WorkerConfig("task_execution", worker_id, self.group))
        worker.redis = self.r
        worker.event_store = self.events
        worker.log_worker_debug = AsyncMock()
        if not no_handler:
            worker.handlers[PROTOCOL] = Counter(worker_id, self.calls)
        (stream, [(mid, fields)]), = await self.r.xreadgroup(self.group, worker_id, {self.ready: ">"}, count=1)
        assert stream == self.ready.encode() and fields == self.original
        pending, = await self.r.xpending_range(stream, self.group, mid, mid, 1)
        assert pending["consumer"] == worker_id.encode()
        await worker._process_with_semaphore(self.ready, mid.decode(), fields)
        self.acks.append(call(stream, self.group.encode(), mid))
        assert self.r.xack.call_args_list == self.acks
        assert not await self.r.xpending_range(stream, self.group, mid, mid, 1)
        assert (worker.messages_processed, worker.messages_failed) == (1, 0)
        assert not await self.r.xreadgroup(self.group, worker_id, {self.ready: ">"})

    @asynccontextmanager
    async def hold(self, target=_START, *, after=False, no_handler=False):
        reached = asyncio.get_running_loop().create_future()
        release = asyncio.Event()
        evaluate = self.r.eval
        early = []

        async def gated(script, *args):
            if reached.done():                     # other deliveries and the test's own operations
                return await evaluate(script, *args)
            if script == target and not after:
                reached.set_result(None)
                await release.wait()
            reply = await evaluate(script, *args)
            if script == pause._PARK:
                early.append(reply)
            if script == target and after:
                reached.set_result(reply)
                await release.wait()
            return reply

        with patch.object(self.r, "eval", gated):
            delivery = asyncio.create_task(self.deliver(no_handler=no_handler))
            try:
                await asyncio.wait({reached, delivery}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
                assert reached.done() and not delivery.done(), "worker did not reach the Redis barrier"
                if target == _START:
                    assert early and all(reply == 0 for reply in early)
                    self.load.assert_awaited_once_with(self.r, self.ref)
                assert not self.r.xack.called
                assert (await self.r.xpending(self.ready, self.group))["pending"] == 1
                yield reached.result()
            finally:
                release.set()
                await asyncio.wait_for(delivery, timeout=10)

    async def pause(self):
        assert await self.r.hmget(self.state, ["status", "paused_at"]) == [b"running", None]
        assert await pause.pause_run(self.r, self.wf)
        status, marker = await self.r.hmget(self.state, ["status", "paused_at"])
        assert status == b"paused" and marker
        return marker

    async def resume(self, count):
        before = await self.entries("task:ready")
        assert await pause.resume_run(self.r, self.wf) == count
        assert await self.r.hmget(self.state, ["status", "paused_at"]) == [b"running", None]
        assert not await self.r.exists(self.parked)
        after = await self.entries("task:ready")
        assert after[:len(before)] == before
        assert [fields for _, fields in after[len(before):]] == [self.original] * count
        if count:
            await self.assert_claimed()

    async def task_events(self):
        return [e for e in await self.events.get_timeline(self.wf) if e.task_id == self.tid]

    async def assert_unstarted(self, expected=None):
        state = await self.r.hgetall(self.task)
        attempts = await get_attempts(self.r, self.wf, self.tid)
        events = [e.event_type.value for e in await self.task_events()]
        completed = await self.entries("task:completed")
        parked = await self.r.hgetall(self.parked)
        assert not self.calls, (state, attempts, events, completed, parked)
        assert state == (expected or {})
        assert not attempts and not events and not completed
        assert not await self.entries("task:failed")

    async def assert_parked(self, marker):
        assert await self.r.hmget(self.state, ["status", "paused_at"]) == [b"paused", marker]
        assert (await self.r.xpending(self.ready, self.group))["pending"] == 0
        await self.assert_unstarted()
        await self.assert_claimed()
        (task_id, raw), = (await self.r.hgetall(self.parked)).items()
        assert task_id == self.tid.encode()
        assert {k.encode(): v.encode() for k, v in json.loads(raw).items()} == self.original
        return raw

    async def assert_completed(self, worker_id, *, redelivered=False):
        assert self.calls == [(worker_id, self.wf, self.tid, params(DOCUMENT))]
        assert not await self.r.exists(self.parked)
        state = await self.r.hgetall(self.task)
        assert state[b"status"] == b"completed" and state[b"attempts"] == b"1"
        assert state[b"workflow_id"] == self.wf.encode() and state[b"worker_id"] == worker_id.encode()
        assert state[b"handler_id"] == f"counter-{worker_id}".encode()
        assert json.loads(state[b"result"]) == {"count": 2}
        attempt, = await get_attempts(self.r, self.wf, self.tid)
        assert attempt["status"] == "completed" and attempt["worker_id"] == worker_id
        assert attempt["execution_id"] == state[b"execution_id"].decode()
        assert attempt["input_fingerprint"] == fingerprint(params(self.ref), PROTOCOL)
        start, finish = await self.task_events()
        assert (start.event_type, finish.event_type) == (EventType.TASK_STARTED, EventType.TASK_COMPLETED)
        assert start.data["execution_id"] == attempt["execution_id"]
        assert start.data["worker_id"] == finish.data["worker_id"] == worker_id
        assert finish.data["result"] == {"count": 2}
        messages = [fields for _, fields in await self.entries("task:completed")]
        assert [m.get(b"redelivered") for m in messages] == ([None, b"1"] if redelivered else [None])
        assert messages[0][b"worker_id"] == worker_id.encode()
        assert all(m[b"task_id"] == self.tid.encode() and m[b"result"] == state[b"result"] for m in messages)
        assert not await self.entries("task:failed")


@pytest.fixture
async def run(monkeypatch):
    # Keep archiving and background sealing out of cancellation. The run and
    # task cancellation writes and their messages go to Redis as usual.
    monkeypatch.setattr(workflows, "mark_finished", AsyncMock())
    async with aioredis.from_url(REDIS_URL, db=TEST_DB) as redis:
        case = Run(redis)
        case.load = AsyncMock(wraps=blobs.load)
        monkeypatch.setattr(blobs, "load", case.load)
        await case.dispatch()
        try:
            yield case
        finally:
            await redis.xgroup_destroy(case.ready, case.group)
            for name in ("task:ready", "task:completed", "task:failed", "task:cancelled",
                         "workflow:resume", "workflow:cancelled"):
                ids = [mid for mid, _ in await case.entries(name)]
                if ids:
                    await redis.xdel(sh.get_stream_key(name, case.wf), *ids)
            await redis.delete(case.parked, f"task:handler:{case.tid}")
            await delete_run(redis, case.wf)


async def test_pause_wins_at_start(run):
    async with run.hold():
        await run.assert_unstarted()
        assert not await run.r.exists(run.parked)
        marker = await run.pause()

    late = await run.assert_parked(marker)
    # A second delivery of exactly that entry in the same pause takes the
    # early path. Both copies are ACKed and share one parked value.
    await run.r.xadd(run.ready, run.original)
    await run.deliver("second")
    assert await run.assert_parked(marker) == late
    assert run.load.await_count == 1
    await run.resume(1)
    await run.deliver("resumed")
    await run.assert_completed("resumed")


async def test_two_deliveries_while_paused_are_sent_once_on_resume(run):
    marker = await run.pause()
    await run.deliver()
    first = await run.assert_parked(marker)
    assert not await pause.pause_run(run.r, run.wf)
    await run.r.xadd(run.ready, run.original)
    await run.deliver("second")
    assert await run.assert_parked(marker) == first
    run.load.assert_not_awaited()
    await run.resume(1)
    await run.deliver("resumed")
    await run.assert_completed("resumed")


async def test_resume_before_start_leaves_nothing_parked(run):
    async with run.hold():
        await run.pause()
        await run.resume(0)
        await run.assert_unstarted()
    await run.assert_completed("first")


async def test_start_wins_before_pause_even_if_its_reply_is_still_in_flight(run):
    async with run.hold(after=True):
        state = await run.r.hgetall(run.task)
        assert state[b"status"] == b"running" and state[b"worker_id"] == b"first"
        assert not run.calls and not await get_attempts(run.r, run.wf, run.tid)
        marker = await run.pause()
    assert await run.r.hget(run.state, "paused_at") == marker
    assert await run.r.hget(run.task, "execution_id") == state[b"execution_id"]
    await run.assert_completed("first")
    await run.resume(0)


async def test_unpaused_delivery(run):
    await run.deliver()
    await run.assert_completed("first")


async def test_task_cancelled_in_the_gap_is_neither_parked_nor_started(run):
    async with run.hold():
        await run.pause()
        await tasks.cancel_task(run.tid, redis=run.r)
        cancelled = await run.r.hgetall(run.task)
        assert cancelled[b"status"] == b"cancelled"
    await run.assert_unstarted(cancelled)
    assert not await run.r.exists(run.parked)
    await run.resume(0)


async def test_task_cancelled_while_parked_stays_cancelled_on_redelivery(run):
    marker = await run.pause()
    await run.deliver()
    await run.assert_parked(marker)
    await tasks.cancel_task(run.tid, redis=run.r)
    cancelled = await run.r.hgetall(run.task)
    assert cancelled[b"status"] == b"cancelled"
    await run.resume(1)
    await run.deliver("resumed")
    await run.assert_unstarted(cancelled)
    assert not await run.r.exists(run.parked)


async def cancel_run(run, marker):
    assert await workflows.cancel_run(run.r, run.wf) == 1
    assert await run.r.hmget(run.state, ["status", "paused_at"]) == [b"cancelled", marker]
    assert not await run.r.exists(run.parked)
    # The run is final before its cancellation has reached individual tasks.
    assert not await run.r.exists(run.task)


async def assert_cancel_stands(run):
    assert await run.r.hget(run.state, "status") == b"cancelled"
    await run.assert_unstarted()
    assert not await run.r.exists(run.parked)
    assert len(await run.entries("task:ready")) == 1


async def test_run_cancelled_after_pause_before_start(run):
    async with run.hold():
        marker = await run.pause()
        await cancel_run(run, marker)
    await assert_cancel_stands(run)


async def test_run_cancelled_after_resume_before_start(run):
    async with run.hold():
        await run.pause()
        await run.resume(0)
        await cancel_run(run, None)
    await assert_cancel_stands(run)


async def test_run_cancelled_before_early_park_keeps_its_parked_hash_empty(run):
    marker = await run.pause()
    async with run.hold(pause._PARK):
        await cancel_run(run, marker)
    await assert_cancel_stands(run)


async def test_cancelling_a_run_drops_its_parked_task(run):
    marker = await run.pause()
    await run.deliver()
    await run.assert_parked(marker)
    await cancel_run(run, marker)
    await assert_cancel_stands(run)


async def test_completion_in_the_gap_takes_precedence_over_pause(run):
    async with run.hold():
        await run.r.xadd(run.ready, run.original)
        await run.deliver("second")
        await run.assert_completed("second")
        completed = await run.r.hgetall(run.task)
        await run.pause()
    assert await run.r.hgetall(run.task) == completed
    await run.assert_completed("second")
    await run.resume(0)


async def test_duplicate_arriving_after_completion_only_announces_the_result_again(run):
    await run.deliver()
    await run.assert_completed("first")
    completed = await run.r.hgetall(run.task)
    await run.pause()
    await run.r.xadd(run.ready, run.original)
    await run.deliver("second")
    assert await run.r.hgetall(run.task) == completed
    await run.assert_completed("first", redelivered=True)
    await run.resume(0)


async def test_missing_handler_after_early_check_still_reports_failure(run):
    async with run.hold(pause._PARK, after=True, no_handler=True) as reply:
        assert reply == 0
        marker = await run.pause()
    assert await run.r.hget(run.state, "paused_at") == marker
    assert not run.calls and not await get_attempts(run.r, run.wf, run.tid)
    assert not await run.task_events() and not await run.entries("task:completed")
    state = await run.r.hgetall(run.task)
    assert state[b"status"] == b"failed" and b"started_at" not in state
    (_, failure), = await run.entries("task:failed")
    assert failure[b"task_id"] == run.tid.encode() and failure[b"error_type"] == b"ConfigurationError"
    assert not await run.r.exists(run.parked)
    await run.resume(0)
