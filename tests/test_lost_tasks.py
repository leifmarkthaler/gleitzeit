"""Lost task attempts (reconciliation): a task still "running" long after its
timeout is reported as failed - it used to keep its workflow running forever."""

import json
from datetime import datetime, timedelta

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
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
