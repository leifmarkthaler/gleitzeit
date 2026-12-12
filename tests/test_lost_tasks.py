"""Lost task attempts (reconciliation): a task still "running" long after its
timeout is reported as failed - it used to keep its workflow running forever."""

import json
from datetime import datetime, timedelta

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB, open_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import get_attempts, start_attempt
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.reconciliation_worker import WorkflowReconciliationWorker

pytestmark = pytest.mark.redis
WF = "workflow-lost-1"


@pytest.fixture
async def env():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)   # a running `serve` uses database 0
    await r.flushdb()
    await open_run(r, WF)                            # its run (core/run_guard.py)
    worker = WorkflowReconciliationWorker(WorkerConfig(worker_type="reconciliation", worker_id="rec-t",
                                                       consumer_group="g"))
    worker.redis = r
    yield r, worker
    await r.flushdb()
    await r.aclose()


async def running_task(r, task_id, started_ago, timeout=10, deps=()):
    started = (datetime.utcnow() - timedelta(seconds=started_ago)).isoformat()
    await r.hset(sh.get_task_key(task_id, WF), mapping={
        "status": "running", "started_at": started, "execution_id": f"exec-{task_id}", "workflow_id": WF})
    await start_attempt(r, WF, task_id, "task_execution-0", f"exec-{task_id}")
    return {"id": task_id, "key": task_id, "protocol": "python/v1", "timeout": timeout,
            "dependencies": list(deps), "params": {"code": "result = inputs['up']"}}


async def test_lost_task_is_reported_once_with_resolved_input(env):
    r, worker = env
    await r.hset(sh.get_task_key("up", WF), mapping={"status": "completed", "result": json.dumps({"n": 7})})
    tasks = [{"id": "up", "key": "up", "dependencies": [], "params": {}},
             await running_task(r, "stuck", started_ago=600, deps=["up"]),
             await running_task(r, "busy", started_ago=5)]
    await r.hset(sh.get_workflow_key("data", WF), "workflow", json.dumps({"id": WF, "tasks": tasks}))

    assert await worker.detect_lost_tasks(WF) == ["stuck"]
    assert await worker.detect_lost_tasks(WF) == []                   # reported once

    (msg_id, fields), = await r.xrange(sh.get_stream_key("task:failed", WF))
    assert fields[b"task_id"] == b"stuck" and fields[b"error_type"] == b"TaskLost"
    assert json.loads(fields[b"task"])["params"]["inputs"] == {"up": {"n": 7}}   # resolved, ready to retry
    attempt, = await get_attempts(r, WF, "stuck")
    assert attempt["status"] == "lost" and "worker died" in attempt["error"]
    assert (await get_attempts(r, WF, "busy"))[0]["status"] == "running"     # within its timeout


@pytest.mark.redis
async def test_an_interrupted_attempt_is_closed_when_the_task_is_taken_up_again():
    """A worker stopped or restarted mid-task and took it up again: the old
    attempt stayed "running" in the record for good, next to the new one."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.task_record import finish_attempt, get_attempts, start_attempt
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    await open_run(r, "wf-int")
    try:
        await start_attempt(r, "wf-int", "t1", "task_execution-0", "exec-1")     # interrupted here
        await start_attempt(r, "wf-int", "t1", "task_execution-0", "exec-2")     # taken up again
        await finish_attempt(r, "wf-int", "t1", "completed")
        attempts = await get_attempts(r, "wf-int", "t1")
        assert [a["status"] for a in attempts] == ["interrupted", "completed"]
        assert "taken up again" in attempts[0]["error"] and attempts[0]["finished_at"]
    finally:
        await r.flushdb()
        await r.aclose()


async def test_lost_is_decided_by_the_executing_worker_and_the_real_budget(env):
    """Audit 0.5.6, E4: judged by the task field alone (300 s by default), a
    shell task with `params.timeout: 900` was taken for lost at 360 s and run a
    second time in parallel. Now: a live worker's attempt is lost only far
    past its limit, a dead worker's at once, and the limit counts the
    task's own timeout and its extract retries."""
    from gleitzeit.core.worker_registry import register
    r, worker = env
    alive = "task_execution-0@here"
    await register(r, "task_execution", alive, {"worker_id": alive, "worker_type": "task_execution"})

    async def task(task_id, started_ago, worker_id=None, **fields):
        node = await running_task(r, task_id, started_ago)
        node.pop("timeout")
        node.update(fields)
        if worker_id:
            await r.hset(sh.get_task_key(task_id, WF), "worker_id", worker_id)
        return node
    tasks = [
        await task("long_param", 400, alive, params={"command": "sleep", "timeout": 900}),   # within 900 s
        await task("live_overdue", 2 * 3600, alive),                                        # far past it
        await task("live_short", 400, alive),                                               # a live worker: an hour at least
        await task("dead_worker", 90, "task_execution-1@gone"),                             # its worker is gone
        await task("dead_recent", 30, "task_execution-1@gone"),                             # gone, but just now
        await task("extract", 500, None, params={"extract": "json", "invalid_json": {"retry": 2}, "timeout": 200}),
    ]
    await r.hset(sh.get_workflow_key("data", WF), "workflow", json.dumps({"id": WF, "tasks": tasks}))

    assert sorted(await worker.detect_lost_tasks(WF)) == ["dead_worker", "live_overdue"]
    errors = {f[b"task_id"].decode(): f[b"error"].decode()
              for _, f in await r.xrange(sh.get_stream_key("task:failed", WF))}
    assert "task_execution-1@gone is gone" in errors["dead_worker"]
    assert "never arrived" in errors["live_overdue"]
    assert worker.attempt_budget(tasks[-1]) == 600                   # 200 s x 3 calls
