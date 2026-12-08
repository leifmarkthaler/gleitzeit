"""Runs that stayed in Redis forever - found among the leftovers of a
developer's server (2026-12-08), each reproduced here against Redis:

- a cancelled run whose status became "waiting" again: the status update read
  the status, then wrote its own - a cancel in between was overwritten;
- a run stalled for 15 hours, never failed as a zombie: its idle time was
  read from `updated_at` only, which most runs do not have - then it was not
  checked at all;
- a map stuck in "mapping" after its DependencyWorker died: "mapping" counted
  as running, so the run never counted as stalled;
- runs that looked live with only counters in them: a completion arriving
  after the run was deleted made its state again."""

import json
import uuid
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import TEST_DB
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.dependency_worker import DependencyWorker
from gleitzeit.workers.reconciliation_worker import WorkflowReconciliationWorker


@pytest.fixture
async def r():
    client = aioredis.from_url(f"redis://localhost:6379/{TEST_DB}")
    yield client
    await client.aclose()


@pytest.fixture
def wf():
    return f"workflow-stalltest-{uuid.uuid4().hex[:10]}"


@pytest.fixture(autouse=True)
async def _clean(r, wf):
    yield
    keys = [k async for k in r.scan_iter(match=f"*{wf}*")]
    if keys:
        await r.delete(*keys)
    shard = sh.get_shard(wf)
    for status in ("running", "waiting", "cancelled"):
        await r.zrem(f"{{shard:{shard}}}:workflows:by_status:{status}", wf)


def dependency_worker(r):
    w = DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-stall", consumer_group="g"))
    w.redis, w.event_store = r, AsyncMock()
    w.log_worker_debug = AsyncMock()
    return w


def reconciliation_worker(r):
    w = WorkflowReconciliationWorker(WorkerConfig(worker_type="reconciliation", worker_id="rec-stall",
                                                  consumer_group="g", extra={"zombie_threshold": 600}))
    w.redis = r
    return w


@pytest.mark.asyncio
async def test_a_cancel_between_reading_and_writing_the_status_stands(r, wf):
    state = sh.get_workflow_key("state", wf)
    await r.hset(state, mapping={"status": "running", "running_tasks": 0})
    dep = dependency_worker(r)

    async def counts_while_cancelled(workflow_id):
        await r.hset(state, "status", "cancelled")       # the cancel comes in between
        return "waiting", {"waiting": 1}
    dep.compute_workflow_status = counts_while_cancelled
    await dep.check_workflow_status_transition(wf)
    assert (await r.hget(state, "status")) == b"cancelled"   # it became "waiting" before

    # and a paused run keeps "paused"
    await r.hset(state, mapping={"status": "running", "paused_at": "now"})

    async def counts(workflow_id):
        return "waiting", {"waiting": 1}
    dep.compute_workflow_status = counts
    await dep.check_workflow_status_transition(wf)
    assert (await r.hget(state, "status")) == b"running"
    await r.hdel(state, "paused_at")
    await dep.check_workflow_status_transition(wf)            # not paused: it changes
    assert (await r.hget(state, "status")) == b"waiting"


@pytest.mark.asyncio
async def test_idle_time_without_updated_at(r, wf):
    rec = reconciliation_worker(r)
    state = sh.get_workflow_key("state", wf)
    assert await rec.get_last_workflow_activity(wf, sh.get_shard(wf)) is None
    old = datetime.utcnow() - timedelta(hours=15)
    await r.hset(state, mapping={"status": "running", "submitted_at": old.isoformat()})
    found = await rec.get_last_workflow_activity(wf, sh.get_shard(wf))
    assert abs((found - old).total_seconds()) < 1                 # it was None: not checked at all
    # a newer event is newer activity
    await r.xadd(f"{{shard:{sh.get_shard(wf)}}}:events:{wf}", {"type": "task:started"})
    found = await rec.get_last_workflow_activity(wf, sh.get_shard(wf))
    assert (datetime.utcnow() - found).total_seconds() < 5


async def _run(r, wf, statuses, idle_hours):
    """A run in state "running" whose tasks have these statuses, idle for so long."""
    state = sh.get_workflow_key("state", wf)
    since = (datetime.utcnow() - timedelta(hours=idle_hours)).isoformat()
    await r.hset(state, mapping={"status": "running", "started_at": since, "total_tasks": len(statuses)})
    for i, status in enumerate(statuses):
        await r.sadd(sh.get_workflow_key("tasks", wf), f"t{i}")
        await r.hset(sh.get_task_key(f"t{i}", wf), mapping={"status": status})
    return {k: v for k, v in (await r.hgetall(state)).items()}


@pytest.mark.asyncio
async def test_a_stalled_run_is_found(r, wf):
    rec = reconciliation_worker(r)
    workflow = await _run(r, wf, ["completed", "pending"], idle_hours=15)
    found = await rec.check_workflow_consistency(wf, workflow, sh.get_shard(wf))
    assert any(i.startswith("zombie_workflow") for i in found)

    # recent activity: not yet
    workflow = await _run(r, f"{wf}-b", ["completed", "pending"], idle_hours=0)
    assert not any(i.startswith("zombie") for i in
                   await rec.check_workflow_consistency(f"{wf}-b", workflow, sh.get_shard(f"{wf}-b")))
    for k in [k async for k in r.scan_iter(match=f"*{wf}-b*")]:
        await r.delete(k)


@pytest.mark.asyncio
async def test_a_map_waiting_for_nothing_is_stalled_one_with_running_tasks_is_not(r, wf):
    rec = reconciliation_worker(r)
    workflow = await _run(r, wf, ["completed", "mapping", "completed", "pending"], idle_hours=2)
    found = await rec.check_workflow_consistency(wf, workflow, sh.get_shard(wf))
    assert any(i.startswith("zombie_workflow") for i in found)       # "mapping" kept it alive

    other = f"{wf}-c"
    workflow = await _run(r, other, ["mapping", "running", "pending"], idle_hours=2)
    assert not any(i.startswith("zombie") for i in
                   await rec.check_workflow_consistency(other, workflow, sh.get_shard(other)))
    for k in [k async for k in r.scan_iter(match=f"*{other}*")]:
        await r.delete(k)


@pytest.mark.asyncio
async def test_a_completion_after_the_run_was_deleted_makes_no_state(r, wf):
    dep = dependency_worker(r)
    await dep.handle_task_completion(wf, {"task_id": "t-late", "result": json.dumps(1)})
    assert not await r.exists(sh.get_workflow_key("state", wf))       # it made one, with counters
    assert not await r.exists(sh.get_workflow_key("tasks:completed", wf))
