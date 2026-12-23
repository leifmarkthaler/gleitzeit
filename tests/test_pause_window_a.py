"""A run is pausable from the moment its first task is sent (window A).

The dependency worker used to send a run's first tasks before it wrote the run's state, so for a moment a task
was on task:ready - running, or a signal waiting - while the run still read `loaded`, and a pause or added tasks
were refused (409 over HTTP). The run's state is now written first and each first task counts itself when it is
claimed and sent, as every later task does.

Driven in the test process against the test database: the real DependencyWorker.handle_workflow_submission, its
claim script, core.pause, and the resume's repair sweep. The definition comes from the API's own check, and the
`loaded` state is written as the loader leaves it. A hold wraps `_send` so that a pause lands at an exact point of
the submission. A failure of the behaviour under test has the prefix "WINDOW A:"; a broken prerequisite has the
prefix "SETUP:".

The controls (no hold, a delivered-again submission, a worker that dies after its first send, a signal as the
first task) hold both before and after the change.
"""

import asyncio
import json
import uuid

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core.pause import PAUSABLE, pause_run, resume_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker

pytestmark = pytest.mark.redis
HOLD_S = 10.0
STREAMS = ("task:ready", "workflow:resume", "task:completed", "workflow:tasks_added", "workflow:cancelled")


@pytest.fixture
async def db():
    client = aioredis.from_url(f"{REDIS_URL}/{TEST_DB}")            # the test database, not the server's
    runs = []
    yield client, runs
    for wf in runs:
        for stream in STREAMS:
            key = sh.get_stream_key(stream, wf).encode()
            mine = [e[0] for e in await client.xrange(key) if e[1].get(b"workflow_id") == wf.encode()]
            if mine:
                await client.xdel(key, *mine)
        keys = [k async for k in client.scan_iter(match=f"*{wf}*")]
        if keys:
            await client.delete(*keys)
        shard = sh.get_shard(wf)
        for status in ("running", "waiting", "scheduled", "paused"):
            await client.zrem(f"{{shard:{shard}}}:workflows:by_status:{status}".encode(), wf.encode())
    await client.aclose()


async def _loaded(definition):
    from gleitzeit.api.routes.workflows import _check_workflow
    loaded, errors, _ = await _check_workflow(definition)
    assert not errors, f"SETUP: {errors}"
    return loaded


async def _run(db, definition):
    """A run as the loader leaves it: definition stored, status `loaded`."""
    client, runs = db
    wf = f"workflow-windowa-{uuid.uuid4().hex[:10]}"
    runs.append(wf)
    loaded = await _loaded(definition)
    await client.hset(sh.get_workflow_key("state", wf).encode(),
                      mapping={b"workflow_id": wf.encode(), b"status": b"loaded", b"name": b"pause-window-a"})
    await client.hset(sh.get_workflow_key("data", wf).encode(), b"workflow", json.dumps(loaded).encode())
    return wf, loaded


async def _worker(client):
    w = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id=f"dep-windowa-{uuid.uuid4().hex[:6]}",
                                      consumer_group="window-a-test"))
    w.redis = client
    await w.on_initialize()
    return w


def _id_of(loaded, name):
    return next(t["id"] for t in loaded["tasks"] if (t.get("key") or t.get("name")) == name)


async def _entries(client, stream, wf, task_id=None):
    out = []
    for entry_id, f in await client.xrange(sh.get_stream_key(stream, wf).encode()):
        if f.get(b"workflow_id") == wf.encode() and (task_id is None or f.get(b"task_id") == task_id.encode()):
            out.append((entry_id.decode(), {k.decode(): v.decode() for k, v in f.items()}))
    return out


async def _state(client, wf):
    raw = await client.hgetall(sh.get_workflow_key("state", wf).encode())
    return {k.decode(): v.decode() for k, v in raw.items()}


def _counters(state):
    return {k: int(state.get(k, 0) or 0) for k in ("running_tasks", "waiting_tasks", "scheduled_tasks",
                                                    "pending_tasks", "total_tasks")}


TWO = {"name": "pause-window-a", "tasks": [
    {"name": "first", "type": "python", "params": {"code": "result = 1"}},
    {"name": "second", "type": "python", "depends_on": ["first"], "params": {"code": "result = 2"}}]}


def _hold(dep, task_id, before):
    """Wrap _send: hold at `task_id`'s send - before its claim (`before`) or after it."""
    held, release, sent = asyncio.Event(), asyncio.Event(), {}
    real_send = dep._send

    async def gated(workflow_id, tid, resolved, *a, **kw):
        if tid == task_id and before:
            held.set()
            await asyncio.wait_for(release.wait(), HOLD_S)
        result = await real_send(workflow_id, tid, resolved, *a, **kw)
        if tid == task_id:
            sent["result"] = result
            if not before:
                held.set()
                await asyncio.wait_for(release.wait(), HOLD_S)
        return result
    dep._send = gated
    return held, release, sent


# ------------------------------------------------------------------ window A

@pytest.mark.asyncio
async def test_a_run_whose_first_task_was_sent_can_be_paused(db):
    client, _ = db
    wf, loaded = await _run(db, TWO)
    dep, first = await _worker(client), _id_of(loaded, "first")
    held, release, sent = _hold(dep, first, before=False)
    handling = asyncio.ensure_future(dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)}))
    try:
        await asyncio.wait_for(held.wait(), HOLD_S)
        assert sent.get("result") is True, f"SETUP: the first send did not claim: {sent}"
        assert len(await _entries(client, "task:ready", wf, first)) == 1, "SETUP: first is not on task:ready"
        status = (await _state(client, wf)).get("status")
        assert status in PAUSABLE, f"WINDOW A: the run reads {status!r} although its first task was sent"
        assert await pause_run(client, wf) is True, "WINDOW A: the pause was not taken"
    finally:
        release.set()
        await asyncio.wait_for(handling, HOLD_S)
    state = await _state(client, wf)
    assert state.get("status") == "paused" and state.get("paused_at"), state
    assert _counters(state) == {"running_tasks": 1, "waiting_tasks": 0, "scheduled_tasks": 0,
                                "pending_tasks": 1, "total_tasks": 2}, state


@pytest.mark.asyncio
async def test_a_pause_before_the_first_send_keeps_it_pending_until_the_resume(db):
    client, _ = db
    wf, loaded = await _run(db, TWO)
    dep, first = await _worker(client), _id_of(loaded, "first")
    held, release, sent = _hold(dep, first, before=True)
    handling = asyncio.ensure_future(dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)}))
    try:
        await asyncio.wait_for(held.wait(), HOLD_S)
        status = (await _state(client, wf)).get("status")
        assert status in PAUSABLE, f"WINDOW A: the run reads {status!r} when its first task is about to be sent"
        assert await pause_run(client, wf) is True, "WINDOW A: the pause was not taken"
    finally:
        release.set()
        await asyncio.wait_for(handling, HOLD_S)
    assert sent.get("result") is False, f"WINDOW A: the first task was claimed although the run was paused: {sent}"
    assert await _entries(client, "task:ready", wf, first) == [], "WINDOW A: first was sent while paused"
    state = await _state(client, wf)
    assert state.get("status") == "paused", state
    assert _counters(state) == {"running_tasks": 0, "waiting_tasks": 0, "scheduled_tasks": 0,
                                "pending_tasks": 2, "total_tasks": 2}, f"WINDOW A: counters {state}"

    assert await resume_run(client, wf) == 0                        # nothing was parked
    resumes = await _entries(client, "workflow:resume", wf)
    assert len(resumes) == 1 and resumes[0][1].get("kind") == "unpause", f"SETUP: {resumes}"
    assert await dep.process_message(sh.get_stream_key("workflow:resume", wf), *resumes[0]) is True
    assert len(await _entries(client, "task:ready", wf, first)) == 1, "WINDOW A: first not sent once at the resume"
    state = await _state(client, wf)
    assert state.get("status") == "running", state
    assert _counters(state) == {"running_tasks": 1, "waiting_tasks": 0, "scheduled_tasks": 0,
                                "pending_tasks": 1, "total_tasks": 2}, f"WINDOW A: counters {state}"


# ------------------------------------------------------------------ controls (both before and after the change)

@pytest.mark.asyncio
async def test_control_a_submission_without_a_pause_counts_and_sends_as_before(db):
    client, _ = db
    wf, loaded = await _run(db, TWO)
    dep = await _worker(client)
    await dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    state = await _state(client, wf)
    assert state.get("status") == "running" and state.get("initialized_at"), state
    assert _counters(state) == {"running_tasks": 1, "waiting_tasks": 0, "scheduled_tasks": 0,
                                "pending_tasks": 1, "total_tasks": 2}, state
    assert len(await _entries(client, "task:ready", wf, _id_of(loaded, "first"))) == 1
    assert await _entries(client, "task:ready", wf, _id_of(loaded, "second")) == []


@pytest.mark.asyncio
async def test_control_a_submission_delivered_again_sends_and_counts_nothing_twice(db):
    client, _ = db
    wf, loaded = await _run(db, TWO)
    dep = await _worker(client)
    await dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    first_state = await _state(client, wf)
    await dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    state = await _state(client, wf)
    assert _counters(state) == _counters(first_state), (first_state, state)
    assert state.get("initialized_at") == first_state.get("initialized_at")
    assert len(await _entries(client, "task:ready", wf, _id_of(loaded, "first"))) == 1


@pytest.mark.asyncio
async def test_control_a_worker_that_dies_after_its_first_send_leaves_a_run_the_redelivery_completes(db):
    client, _ = db
    wf, loaded = await _run(db, {"name": "pause-window-a", "tasks": [
        {"name": "one", "type": "python", "params": {"code": "result = 1"}},
        {"name": "two", "type": "python", "params": {"code": "result = 2"}},
        {"name": "three", "type": "python", "depends_on": ["one", "two"], "params": {"code": "result = 3"}}]})
    dying = await _worker(client)
    real_send, calls = dying._send, []

    async def dies_after_first(workflow_id, tid, resolved, *a, **kw):
        calls.append(tid)
        if len(calls) == 2:
            raise ConnectionError("the worker died here")
        return await real_send(workflow_id, tid, resolved, *a, **kw)
    dying._send = dies_after_first
    with pytest.raises(ConnectionError):
        await dying.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    fresh = await _worker(client)                                   # the submission is delivered again
    await fresh.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    state = await _state(client, wf)
    assert state.get("status") == "running", state
    assert _counters(state) == {"running_tasks": 2, "waiting_tasks": 0, "scheduled_tasks": 0,
                                "pending_tasks": 1, "total_tasks": 3}, state
    for name in ("one", "two"):
        assert len(await _entries(client, "task:ready", wf, _id_of(loaded, name))) == 1, name
    assert await _entries(client, "task:ready", wf, _id_of(loaded, "three")) == []


@pytest.mark.asyncio
async def test_control_a_signal_as_the_first_task_counts_as_waiting(db):
    client, _ = db
    wf, loaded = await _run(db, {"name": "pause-window-a", "tasks": [
        {"name": "approval", "type": "signal", "method": "signal/wait", "params": {"signal_name": "approved",
                                                                                  "timeout": 60}},
        {"name": "after", "type": "python", "depends_on": ["approval"], "params": {"code": "result = 1"}}]})
    dep = await _worker(client)
    await dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    state = await _state(client, wf)
    assert state.get("status") == "waiting", state
    assert _counters(state) == {"running_tasks": 0, "waiting_tasks": 1, "scheduled_tasks": 0,
                                "pending_tasks": 1, "total_tasks": 2}, state


# ------------------------------------------------------------------ tasks added between the state write and the first send

async def _add_while_held(db, added):
    """Hold the first send before its claim, add `added` through the route function, handle the announcement as
    the dependency worker does, then release. Returns the observations at each point."""
    from gleitzeit.api.routes.workflows import AddTasksRequest, add_tasks
    client, _ = db
    wf, loaded = await _run(db, TWO)
    dep, first = await _worker(client), _id_of(loaded, "first")
    held, release, sent = _hold(dep, first, before=True)
    seen = {}

    async def observe(point):
        state = await _state(client, wf)
        ready = {name: (len(await _entries(client, "task:ready", wf, ids[name])) if name in ids else 0)
                 for name in ["first", "second"] + [t["name"] for t in added]}
        seen[point] = {"status": state.get("status"), **_counters(state), "ready": ready}

    ids = {"first": first, "second": _id_of(loaded, "second")}
    handling = asyncio.ensure_future(dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)}))
    try:
        await asyncio.wait_for(held.wait(), HOLD_S)
        await observe("held")
        answer = await add_tasks(wf, AddTasksRequest(tasks=added, author="window-a-test"), redis=client)
        ids.update({t["name"]: t["task_id"] for t in answer["tasks"]})
        await observe("added")
        announced = await _entries(client, "workflow:tasks_added", wf)
        assert len(announced) == 1, f"SETUP: {announced}"
        assert await dep.process_message(sh.get_stream_key("workflow:tasks_added", wf), *announced[0]) is True
        await observe("handled")
    finally:
        release.set()
        await asyncio.wait_for(handling, HOLD_S)
    await observe("released")
    assert sent.get("result") is True, f"SETUP: the held first send did not claim: {sent}"
    return seen


def _expect(seen, point, status, running, pending, total, ready):
    got = seen[point]
    want = {"status": status, "running_tasks": running, "waiting_tasks": 0, "scheduled_tasks": 0,
            "pending_tasks": pending, "total_tasks": total, "ready": ready}
    assert got == want, f"ADDED TASKS at {point}: {got} != {want}; all: {seen}"


@pytest.mark.asyncio
async def test_control_a_tasks_added_before_the_first_send_are_counted_sent_once_and_the_run_stays_pausable(db):
    seen = await _add_while_held(db, [
        {"name": "free", "type": "python", "params": {"code": "result = 3"}},
        {"name": "after_first", "type": "python", "depends_on": ["first"], "params": {"code": "result = 4"}}])
    none = {"first": 0, "second": 0, "free": 0, "after_first": 0}
    _expect(seen, "held", "running", 0, 2, 2, none)
    _expect(seen, "added", "running", 0, 4, 4, none)
    _expect(seen, "handled", "running", 1, 3, 4, {**none, "free": 1})
    _expect(seen, "released", "running", 2, 2, 4, {**none, "free": 1, "first": 1})
    assert all(seen[p]["status"] in PAUSABLE for p in seen)


@pytest.mark.asyncio
async def test_control_a_a_dependent_added_before_the_first_send_leaves_nothing_in_flight_and_the_run_running(db):
    seen = await _add_while_held(db, [
        {"name": "after_first", "type": "python", "depends_on": ["first"], "params": {"code": "result = 4"}}])
    none = {"first": 0, "second": 0, "after_first": 0}
    _expect(seen, "held", "running", 0, 2, 2, none)
    _expect(seen, "added", "running", 0, 3, 3, none)
    _expect(seen, "handled", "running", 0, 3, 3, none)            # every task pending: progress_status -> running
    _expect(seen, "released", "running", 1, 2, 3, {**none, "first": 1})
    assert all(seen[p]["status"] in PAUSABLE for p in seen)


# ------------------------------------------------------------------ a worker death and a cancel in the same interval

THREE = {"name": "pause-window-a", "tasks": [
    {"name": "one", "type": "python", "params": {"code": "result = 1"}},
    {"name": "two", "type": "python", "params": {"code": "result = 2"}},
    {"name": "three", "type": "python", "depends_on": ["one", "two"], "params": {"code": "result = 3"}}]}


async def _point(client, wf, ids):
    state = await _state(client, wf)
    ready = {name: len(await _entries(client, "task:ready", wf, tid)) for name, tid in ids.items()}
    return {"status": state.get("status"), **_counters(state), "ready": ready}


@pytest.mark.asyncio
async def test_control_a_worker_that_dies_after_the_state_write_before_any_send_is_completed_by_the_redelivery(db):
    client, _ = db
    wf, loaded = await _run(db, THREE)
    ids = {n: _id_of(loaded, n) for n in ("one", "two", "three")}
    dying = await _worker(client)

    async def dies_at_once(*a, **kw):
        raise ConnectionError("the worker died here")
    dying._send = dies_at_once
    with pytest.raises(ConnectionError):
        await dying.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    running_index = f"{{shard:{sh.get_shard(wf)}}}:workflows:by_status:running".encode()
    died = await _point(client, wf, ids)
    assert died == {"status": "running", "running_tasks": 0, "waiting_tasks": 0, "scheduled_tasks": 0,
                    "pending_tasks": 3, "total_tasks": 3, "ready": {"one": 0, "two": 0, "three": 0}}, died
    assert await client.zscore(running_index, wf.encode()) is not None

    fresh = await _worker(client)                                   # the submission is delivered again
    await fresh.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)})
    again = await _point(client, wf, ids)
    assert again == {"status": "running", "running_tasks": 2, "waiting_tasks": 0, "scheduled_tasks": 0,
                     "pending_tasks": 1, "total_tasks": 3, "ready": {"one": 1, "two": 1, "three": 0}}, again
    assert await client.zscore(running_index, wf.encode()) is not None


@pytest.mark.asyncio
async def test_control_a_cancel_between_the_state_write_and_the_first_send_is_stopped_at_pickup(db):
    """The claim does not look at a finished run: the held send goes out after the cancel and moves the counters of
    the cancelled run; the execution worker's finished-run check acknowledges it and runs nothing."""
    from unittest.mock import AsyncMock
    from gleitzeit.api.routes.workflows import cancel_workflow
    from gleitzeit.core.models import TaskResult, TaskStatus
    from gleitzeit.core.task_record import attempts_key
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker

    client, _ = db
    wf, loaded = await _run(db, TWO)
    ids = {n: _id_of(loaded, n) for n in ("first", "second")}
    dep, first = await _worker(client), ids["first"]
    held, release, sent = _hold(dep, first, before=True)
    handling = asyncio.ensure_future(dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)}))
    try:
        await asyncio.wait_for(held.wait(), HOLD_S)
        await cancel_workflow(wf, redis=client)
        cancelled = await _point(client, wf, ids)
    finally:
        release.set()
        await asyncio.wait_for(handling, HOLD_S)
    released = await _point(client, wf, ids)
    base = {"waiting_tasks": 0, "scheduled_tasks": 0, "total_tasks": 2}
    assert cancelled == {"status": "cancelled", "running_tasks": 0, "pending_tasks": 2, **base,
                         "ready": {"first": 0, "second": 0}}, cancelled
    assert sent.get("result") is True, sent
    assert released == {"status": "cancelled", "running_tasks": 1, "pending_tasks": 1, **base,
                        "ready": {"first": 1, "second": 0}}, released

    entered = []

    class Stub:
        handler_id = "stub-handler"

        def get_capabilities(self):
            return {"task_types": []}

        def replay_defaults(self):
            return {}

        async def execute(self, task):
            entered.append(task.id)
            return TaskResult(task_id=task.id, workflow_id=task.workflow_id, status=TaskStatus.COMPLETED,
                              result={"value": 1}, handler_id=self.handler_id)

    ex = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id=f"exec-windowa-{uuid.uuid4().hex[:6]}",
                                          consumer_group="window-a-test"))
    ex.redis, ex.event_store = client, AsyncMock()
    ex.log_worker_info = ex.log_worker_debug = ex.log_worker_warning = AsyncMock()
    ex.handlers = {"python/v1": Stub()}
    entry = (await _entries(client, "task:ready", wf, first))[0]
    assert await ex.process_message(sh.get_stream_key("task:ready", wf), *entry) is True
    assert entered == []
    assert await client.lrange(attempts_key(first, wf).encode(), 0, -1) == []
    status = (await client.hget(sh.get_task_key(first, wf).encode(), b"status") or b"").decode()
    assert status not in ("running", "completed"), status
    after = await _point(client, wf, ids)
    assert {k: after[k] for k in ("status", "running_tasks", "pending_tasks")} == \
        {"status": "cancelled", "running_tasks": 1, "pending_tasks": 1}, after
