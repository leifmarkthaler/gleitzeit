"""
In-progress workflow status and blocking on failure (DependencyWorker), against real Redis.

Regression: compute_workflow_status read a key that is never written and returned
"pending" for every workflow, so each task completion flipped a running workflow to
"pending" (and out of the by_status:running index reconciliation scans).
"""

import json
import uuid

import pytest
import redis.asyncio as aioredis

from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker
from conftest import TEST_DB, TEST_REDIS_URL


pytestmark = [pytest.mark.asyncio,
              pytest.mark.redis]


@pytest.fixture
async def env():
    client = aioredis.from_url(TEST_REDIS_URL)     # this process's test database, not the server's
    worker = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="t", consumer_group="g"))
    worker.redis = client
    wf = f"workflow-test-{uuid.uuid4().hex[:12]}"
    created = []

    async def setup(tasks, statuses=None, state=None):
        """tasks: {id: protocol}; statuses: {id: {field: value}}"""
        key = sh.get_workflow_key("data", wf).encode()
        methods = {"signal/v1": "signal/wait", "timer/v1": "timer/sleep"}     # as the loader sets them
        await client.hset(key, b"workflow", json.dumps(
            {"tasks": [{"id": t, "protocol": p, "method": methods.get(p, p.split("/")[0] + "/execute")}
                       for t, p in tasks.items()]}))
        created.append(key)
        statuses = dict(statuses or {})
        for tid in statuses.pop("_dispatched", []):
            await client.sadd(sh.get_workflow_key("tasks:running", wf).encode(), tid.encode())
        for tid, fields in statuses.items():
            tkey = sh.get_task_key(tid, wf).encode()
            await client.hset(tkey, mapping=fields)
            created.append(tkey)
        skey = sh.get_workflow_key("state", wf).encode()
        await client.hset(skey, mapping=state or {"status": "running"})   # every run has its state
        created.append(skey)

    yield worker, client, wf, setup, created
    shard = sh.get_shard(wf)
    created += [f"{{shard:{shard}}}:workflows:by_status:{s}".encode() for s in ("running", "scheduled", "pending")]
    for name in ("dependency:graph", "tasks:completed", "tasks:failed", "tasks:running", "tasks:blocked"):
        created.append(sh.get_workflow_key(name, wf).encode())
    # by_status indexes are shared: only remove our member
    for key in created:
        if b"by_status" in key:
            await client.zrem(key, wf)
        else:
            await client.delete(key)
    await client.aclose()


@pytest.mark.parametrize("tasks,statuses,expected", [
    ({"a": "python/v1", "b": "python/v1"}, {"a": {"status": "completed"}}, "running"),
    ({"a": "python/v1", "b": "python/v1"}, {"a": {"status": "completed"}, "b": {"execution_id": "x"}}, "running"),
    # b dispatched, its worker has not set a status yet: counted by its type
    ({"a": "python/v1", "b": "timer/v1"}, {"a": {"status": "completed"}, "_dispatched": ["b"]}, "scheduled"),
    ({"a": "python/v1", "b": "signal/v1"}, {"a": {"status": "completed"}, "_dispatched": ["b"]}, "waiting"),
    # c not dispatched: it waits for the others and does not keep the run "running"
    ({"a": "signal/v1", "c": "python/v1"}, {"a": {"status": "waiting"}}, "waiting"),
    ({"a": "timer/v1", "c": "python/v1"}, {"a": {"status": "scheduled"}}, "scheduled"),
    ({"a": "http/v1"}, {"a": {"status": "scheduled", "timer_type": "retry"}}, "scheduled"),
    ({"a": "python/v1", "b": "python/v1"}, {"a": {"status": "completed"}, "b": {"status": "skipped"}}, None),
])
async def test_compute_status(env, tasks, statuses, expected):
    worker, _, wf, setup, _ = env
    await setup(tasks, statuses)
    status, _ = await worker.compute_workflow_status(wf)
    assert status == expected


async def test_missing_definition_means_no_change(env):
    worker, _, wf, _, _ = env
    assert (await worker.compute_workflow_status(wf))[0] is None


async def test_running_workflow_stays_running_after_a_completion(env):
    worker, client, wf, setup, _ = env
    await setup({"a": "python/v1", "b": "python/v1"}, {"a": {"status": "completed"}},
                state={"status": "running"})
    await worker.check_workflow_status_transition(wf)
    assert await client.hget(sh.get_workflow_key("state", wf).encode(), b"status") == b"running"


async def test_transition_to_scheduled_moves_index(env):
    worker, client, wf, setup, _ = env
    await setup({"a": "python/v1", "b": "timer/v1"}, {"a": {"status": "completed"}, "_dispatched": ["b"]},
                state={"status": "running"})
    shard = sh.get_shard(wf)
    await client.zadd(f"{{shard:{shard}}}:workflows:by_status:running", {wf: 1})

    await worker.check_workflow_status_transition(wf)

    assert await client.hget(sh.get_workflow_key("state", wf).encode(), b"status") == b"scheduled"
    assert await client.zscore(f"{{shard:{shard}}}:workflows:by_status:running", wf) is None
    assert await client.zscore(f"{{shard:{shard}}}:workflows:by_status:scheduled", wf) is not None


async def test_failed_workflow_blocks_tasks_that_will_never_run(env):
    worker, client, wf, setup, created = env
    # a failed for good, b completed, c executing, d never dispatched, e waiting for a retry
    await setup({t: "python/v1" for t in "abcde"},
                {"c": {"execution_id": "x"}, "e": {"status": "scheduled", "timer_type": "retry"}})
    await client.hset(sh.get_workflow_key("dependency:graph", wf).encode(),
                      mapping={t: "[]" for t in "abcde"})
    await client.sadd(sh.get_workflow_key("tasks:failed", wf).encode(), "a")
    await client.sadd(sh.get_workflow_key("tasks:completed", wf).encode(), "b")
    await client.sadd(sh.get_workflow_key("tasks:running", wf).encode(), "a", "b", "c", "e")
    created += [sh.get_task_key(t, wf).encode() for t in "abd"]

    blocked = await worker._block_unstarted_tasks(wf, "a")

    assert blocked == ["d", "e"]
    for t in ("d", "e"):
        h = await client.hgetall(sh.get_task_key(t, wf).encode())
        assert h[b"status"] == b"blocked" and h[b"blocked_by"] == b"a"
    assert await client.hget(sh.get_task_key("c", wf).encode(), b"status") is None  # untouched
    assert await client.smembers(sh.get_workflow_key("tasks:blocked", wf).encode()) == {b"d", b"e"}
