"""A pause before a loop's first step is sent holds that step until the resume, then it runs once (window B).

For a run whose only roots are collectors, the run reads `running` before the loop's first step is sent. A pause
in that moment is accepted, and the step correctly does not start until the resume. The end-to-end pause tests
therefore wait for the task they are about to have started (tests/pause_ready.py); this test checks the held path
itself, deterministically, through to the step's completion.

Driven in the test process against the test database: the real DependencyWorker (the submission, the expansion,
`_send` and its claim script, the workflow:resume entry, task:completed), core.pause and core.run_graph, and the
real TaskExecutionWorker.process_message with a stand-in handler. The definition comes from the API's own check,
and the `loaded` state is written as the loader leaves it. A hold wraps `_send` and stops before the step's claim.
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import run_graph
from gleitzeit.core.models import TaskResult, TaskStatus
from gleitzeit.core.pause import pause_run, resume_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import attempts_key
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker

pytestmark = pytest.mark.redis
HOLD_S = 10.0
STREAMS = ("task:ready", "workflow:resume", "task:completed")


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


async def _entries(client, stream, wf, task_id=None):
    out = []
    for entry_id, f in await client.xrange(sh.get_stream_key(stream, wf).encode()):
        if f.get(b"workflow_id") == wf.encode() and (task_id is None or f.get(b"task_id") == task_id.encode()):
            out.append((entry_id.decode(), {k.decode(): v.decode() for k, v in f.items()}))
    return out


class Stub:
    """Stand-in handler: records each entry, returns a valid completed TaskResult."""

    handler_id = "stub-handler"

    def __init__(self):
        self.entered = []

    def get_capabilities(self):
        return {"task_types": []}

    def replay_defaults(self):
        return {}

    async def execute(self, task):
        self.entered.append(task.id)
        return TaskResult(task_id=task.id, workflow_id=task.workflow_id, status=TaskStatus.COMPLETED,
                          result={"value": 1}, handler_id=self.handler_id)


def _execution_worker(client, stub):
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
    w = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id=f"exec-windowb-{uuid.uuid4().hex[:6]}",
                                         consumer_group="window-b-test"))
    w.redis, w.event_store = client, AsyncMock()
    w.log_worker_info = w.log_worker_debug = w.log_worker_warning = AsyncMock()
    w.handlers = {"python/v1": stub}
    return w


async def _task(client, wf, task_id):
    return {k.decode(): v.decode() for k, v in (await client.hgetall(sh.get_task_key(task_id, wf).encode())).items()}


async def _attempts(client, wf, task_id):
    return [json.loads(x) for x in await client.lrange(attempts_key(task_id, wf).encode(), 0, -1)]


@pytest.mark.asyncio
async def test_window_b_an_unsent_loop_step_waits_for_the_resume_then_runs_once(db):
    import gleitzeit as gz
    from gleitzeit.api.routes.workflows import _check_workflow

    @gz.task
    def step(previous):
        return (previous or 0) + 1

    @gz.workflow
    def looped():
        gz.loop(lambda previous: step(previous, name="step"), start=0, max_iterations=2, name="steps")

    client, runs = db
    wf = f"workflow-windowb-{uuid.uuid4().hex[:10]}"
    runs.append(wf)
    loaded, errors, _ = await _check_workflow(looped.to_dict())
    assert not errors, f"SETUP: {errors}"
    await client.hset(sh.get_workflow_key("state", wf).encode(),
                      mapping={b"workflow_id": wf.encode(), b"status": b"loaded", b"name": b"pause-window-b"})
    await client.hset(sh.get_workflow_key("data", wf).encode(), b"workflow", json.dumps(loaded).encode())
    dep = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id=f"dep-windowb-{uuid.uuid4().hex[:6]}",
                                        consumer_group="window-b-test"))
    dep.redis = client
    await dep.on_initialize()

    held, release, seen = asyncio.Event(), asyncio.Event(), {}
    real_send = dep._send

    async def gated(workflow_id, task_id, resolved, *a, **kw):
        if resolved is not None and (resolved.get("key") or resolved.get("name")) == "step#1" and not seen:
            seen["id"] = task_id                                     # the loop's first step: held BEFORE its claim
            held.set()
            await asyncio.wait_for(release.wait(), HOLD_S)
        return await real_send(workflow_id, task_id, resolved, *a, **kw)
    dep._send = gated
    handling = asyncio.ensure_future(dep.handle_workflow_submission(wf, {"workflow": json.dumps(loaded)}))
    try:
        await asyncio.wait_for(held.wait(), HOLD_S)
        assert await client.hget(sh.get_workflow_key("state", wf).encode(), b"status") == b"running"
        assert await pause_run(client, wf)                           # accepted: the run reads running
    finally:
        release.set()
        await asyncio.wait_for(handling, HOLD_S)

    step1 = seen["id"]
    ids = {(t.decode() if isinstance(t, bytes) else t) for t in await run_graph.task_ids(client, wf)}
    assert step1 in ids                                              # the expanded step is in the committed graph
    assert await _entries(client, "task:ready", wf, step1) == []     # not dispatched while paused
    assert (await _task(client, wf, step1)).get("status") in (None, "pending")
    assert await _attempts(client, wf, step1) == []                 # no attempt before the resume

    assert await resume_run(client, wf) == 0                         # nothing was parked
    resumes = await _entries(client, "workflow:resume", wf)
    assert len(resumes) == 1 and resumes[0][1].get("kind") == "unpause", resumes
    assert await dep.process_message(sh.get_stream_key("workflow:resume", wf), *resumes[0]) is True
    ready = await _entries(client, "task:ready", wf, step1)
    assert len(ready) == 1, ready                                    # exactly one dispatch, for this step
    stub = Stub()
    ex = _execution_worker(client, stub)
    assert await ex.process_message(sh.get_stream_key("task:ready", wf), *ready[0]) is True
    assert stub.entered == [step1] and len(await _attempts(client, wf, step1)) == 1
    task = await _task(client, wf, step1)
    assert task.get("status") == "completed" and task.get("completed_at"), task
    completions = await _entries(client, "task:completed", wf, step1)
    assert len(completions) == 1, completions
    assert await dep.process_message(sh.get_stream_key("task:completed", wf), *completions[0]) is True
    assert await client.sismember(sh.get_workflow_key("tasks:completed", wf).encode(), step1.encode())
