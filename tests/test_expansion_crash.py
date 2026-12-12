"""E05 (adversarial audit): a map (or loop) commits its tasks, then sends the
ready ones. A worker that died in between left them committed and unsent; the
message is delivered again, and its second handling must send them - the
expansion guard says "expanded" and skips the map itself. Per trigger: the
completion of a dependency, the submission (a map ready at the start). A
failure does not expand a map: a map's join rule is its items', a failed
dependency blocks it."""

import json
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL, open_run
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker
from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2

pytestmark = pytest.mark.redis
WF = "workflow-expansion-crash"


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def _worker(r):
    worker = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-crash", consumer_group="g"))
    worker.redis = r
    worker.event_store = AsyncMock()
    for name in ("log_worker_debug", "log_worker_info", "log_worker_error", "log_worker_warning"):
        setattr(worker, name, AsyncMock())
    return worker


async def _submitted(r, join):
    loader = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="t", consumer_group="t",
                                                 batch_size=1))
    workflow = await loader.transform_workflow({"name": "crash", "tasks": [
        {"name": "a", "type": "python", "params": {"code": "result = 1"}},
        {"name": "m", "type": "python", "depends_on": ["a"], "map": [1, 2], "join": join,
         "params": {"code": "result = inputs['item']", "inputs": {"item": "${item}"}}},
    ]}, WF)
    await open_run(r, WF, status="submitted")       # claimed, as POST /workflows does
    worker = _worker(r)
    await worker.handle_workflow_submission(WF, {"workflow": json.dumps(workflow)})
    return worker, {t["key"]: t["id"] for t in workflow["tasks"]}


async def _sent(r):
    return {json.loads(m[b"task"]).get("key") for _, m in
            await r.xrange(sh.get_stream_key("task:ready", WF).encode())}


async def _dies_after_commit(worker, handle):
    """Handle the message; the worker dies right after the map's commit."""
    decide = worker._decide
    calls = []

    async def dying(*args, **kwargs):
        if worker._expanding and not calls:
            calls.append(1)
            raise ConnectionError("worker died after the commit")
        return await decide(*args, **kwargs)
    worker._expanding = False
    expand_now = worker._expand_now

    async def expanding(*args, **kwargs):
        worker._expanding = True
        return await expand_now(*args, **kwargs)
    worker._decide, worker._expand_now = dying, expanding
    with pytest.raises(ConnectionError):
        await handle()
    assert calls, "the map was not expanded"


async def test_a_completion_delivered_again_sends_the_committed_items(r):
    worker, ids = await _submitted(r, "all_succeeded")
    await r.hset(sh.get_task_key(ids["a"], WF).encode(), mapping={b"status": b"completed", b"result": b"1"})
    message = {"task_id": ids["a"], "result": "1"}
    await _dies_after_commit(worker, lambda: worker.handle_task_completion(WF, message))
    assert not {"m[0]", "m[1]"} & await _sent(r)                  # committed, not sent
    await _worker(r).handle_task_completion(WF, message)          # delivered again
    assert {"m[0]", "m[1]"} <= await _sent(r)
    state = await r.hgetall(sh.get_workflow_key("state", WF).encode())
    # counted once: the map and its two items running, a completed - not the map twice
    assert (state[b"running_tasks"], state[b"pending_tasks"], state[b"completed_tasks"]) == (b"3", b"0", b"1")


async def test_a_submission_delivered_again_sends_the_committed_items(r):
    """A map ready at the start (a literal list, no dependencies) is expanded
    while the submission is handled."""
    loader = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="t", consumer_group="t",
                                                 batch_size=1))
    workflow = await loader.transform_workflow({"name": "crash", "tasks": [
        {"name": "m", "type": "python", "map": [1, 2],
         "params": {"code": "result = inputs['item']", "inputs": {"item": "${item}"}}},
    ]}, WF)
    message = {"workflow": json.dumps(workflow)}
    await open_run(r, WF, status="submitted")
    worker = _worker(r)
    await _dies_after_commit(worker, lambda: worker.handle_workflow_submission(WF, message))
    assert not {"m[0]", "m[1]"} & await _sent(r)
    await _worker(r).handle_workflow_submission(WF, message)      # delivered again
    assert {"m[0]", "m[1]"} <= await _sent(r)
