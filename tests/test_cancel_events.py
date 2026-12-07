"""A cancelled task is in the run's events (task:cancelled), like every other
task outcome - a cancel by the API (POST /tasks/{id}/cancel) or of the whole
run used to leave none; only blocks by a validation did. Against Redis db 15."""

import json
import uuid

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core.event_store import EventStore
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker

pytestmark = [pytest.mark.asyncio, pytest.mark.redis]


@pytest.fixture
async def env(monkeypatch):
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)     # a running `serve` uses database 0
    worker = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="t", consumer_group="g"))
    worker.redis = client
    worker.event_store = EventStore(client)
    wf = f"workflow-test-{uuid.uuid4().hex[:12]}"

    async def nothing(*args, **kwargs):
        return None
    # what follows a cancel (dependents, completion) is not what this tests
    for name in ("_absorbed", "_dispatch", "check_workflow_completion", "check_workflow_status_transition"):
        monkeypatch.setattr(worker, name, nothing)

    async def no_dependents(*args):
        return []
    monkeypatch.setattr(worker, "_evaluate_dependents", no_dependents)

    yield worker, client, wf
    async for key in client.scan_iter(match=f"*{wf}*"):
        await client.delete(key)
    await client.aclose()


async def cancel_events(client, wf):
    entries = await client.xrange(f"{{shard:{sh.get_shard(wf)}}}:events:{wf}".encode())
    return [(e[b"event_type"].decode(), e[b"task_id"].decode(), json.loads(e[b"data"]))
            for _, e in entries if e[b"event_type"] == b"task:cancelled"]


@pytest.mark.parametrize("run_status,reason", [
    ("running", "user_requested"),          # POST /tasks/{id}/cancel: the run goes on
    ("cancelled", "workflow_cancelled"),    # POST /workflows/{id}/cancel: each open task
])
async def test_a_cancel_is_recorded_once(env, run_status, reason):
    worker, client, wf = env
    await client.hset(sh.get_workflow_key("state", wf).encode(), mapping={"status": run_status})

    message = {"task_id": "t1", "reason": reason}
    await worker.handle_task_cancellation(wf, message)
    await worker.handle_task_cancellation(wf, message)          # redelivered: not twice

    events = await cancel_events(client, wf)
    assert len(events) == 1
    event_type, task_id, data = events[0]
    assert task_id == "t1" and data["reason"] == reason and data["status"] == "cancelled"
