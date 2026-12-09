"""A definition the loader cannot accept is refused - the run fails with the
reason, is listed and has a report - whatever went wrong while checking it. It
used to be retried five times, moved to the dead-letter queue and left
"submitted" for good, invisible in the UI (found with a playground workflow:
a loop in a map body with a task of the loop's own name)."""

import asyncio
import json

import pytest
import redis.asyncio as aioredis

from gleitzeit.client import GleitzeitClient
from conftest import API_URL, REDIS_URL, TEST_DB
from test_e2e import py


async def _settled(c, wf, timeout=20):
    for _ in range(timeout * 4):
        state = (await c._request("GET", f"/workflows/{wf}")).get("state") or {}
        if state.get("status") not in (None, "submitted", "loaded", "running"):
            return state
        await asyncio.sleep(0.25)
    raise AssertionError(f"{wf} still {state.get('status')}")


@pytest.mark.api
async def test_a_loop_and_a_task_in_its_body_with_one_name_are_refused():
    definition = {"name": "name-clash", "tasks": [
        py("items", "result = [1, 2]"),
        {"name": "each", "depends_on": ["items"], "map": "${items}", "tasks": [
            {"name": "review", "loop": {"start": 0, "max_iterations": 2, "tasks": [
                py("review", "result = 1"),                              # the loop's own name
                py("next", "result = 2", ["review"])]}}]}]}
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(definition)).workflow_id
        state = await _settled(c, wf)
        report = await c.get_workflow_report(wf)
        listed = await c._request("GET", "/workflows/list", params={"limit": 50})
    assert state["status"] == "failed" and "the name is used in its body already" in state["error"]
    assert report["run"]["rejected"] is True and report["definition"]["as_submitted"]["name"] == "name-clash"
    assert any(w["workflow_id"] == wf for w in listed["workflows"])                 # visible, not lost


@pytest.mark.redis
async def test_whatever_fails_while_checking_refuses_the_run(monkeypatch):
    """An unexpected error in the check (a bug, an edge case) goes wrong every
    time for this definition - refused with the reason, not retried."""
    from gleitzeit.workers.base import WorkerConfig
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    from gleitzeit.core.sharding import default_sharding

    worker = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="refusal-test",
                                                 consumer_group="refusal-test", redis_url=REDIS_URL, batch_size=1))
    worker.redis = aioredis.from_url(REDIS_URL, db=TEST_DB)             # a running `serve` uses database 0
    await worker.redis.flushdb()

    def boom(workflow, *args, **kwargs):
        raise RuntimeError("an edge case nobody thought of")
    monkeypatch.setattr(worker, "validate_workflow", boom)
    wf = "workflow-refusal-test"
    try:
        acked = await worker.process_message("workflow:load", "1-0", {
            "workflow_id": wf, "workflow": json.dumps({"name": "edge", "tasks": [py("a", "result = 1")]})})
        state = {k.decode(): v.decode() for k, v in
                 (await worker.redis.hgetall(default_sharding.get_workflow_key("state", wf).encode())).items()}
    finally:
        await worker.redis.flushdb()
        await worker.redis.aclose()
    assert acked is True                                            # not left for a retry
    assert state["status"] == "failed" and state["name"] == "edge"
    assert "the definition could not be checked: an edge case nobody thought of" in state["error"]


@pytest.mark.redis
async def test_a_submitted_run_is_listed_before_it_is_loaded():
    """In the run index (the lists) from the moment it is submitted, with its name:
    a run the loader has not taken yet (busy, stuck, down) was in no list."""
    from gleitzeit.api.routes.workflows import _enqueue
    from gleitzeit.core import run_index as RI
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)                        # no loader reads database 15
    await r.flushdb()
    try:
        await _enqueue(r, {"name": "waiting", "tasks": [py("a", "result = 1")]}, "workflow-not-loaded-yet",
                       labels=["x"])
        runs, total = await RI.list_runs(r, 10)
    finally:
        await r.flushdb()
        await r.aclose()
    (run,) = [w for w in runs if w["workflow_id"] == "workflow-not-loaded-yet"]
    assert (run["status"], run["name"], run["labels"]) == ("submitted", "waiting", ["x"]) and total == 1


@pytest.mark.redis
async def test_a_run_s_tasks_can_be_looked_up_before_they_are_listed(monkeypatch):
    """The lookups (task -> run, run -> shard) are written before the run's
    graph: once the graph is there its tasks are listed, and a task looked up
    then was "Task not found" (GET /tasks/{id}, a busy CI runner)."""
    from gleitzeit.core import commits, run_graph
    from gleitzeit.workers.base import WorkerConfig
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2

    worker = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="order-test",
                                                 consumer_group="order-test", redis_url=REDIS_URL, batch_size=1))
    worker.redis = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await worker.redis.flushdb()
    seen = {}
    real_commit = commits.commit_definition

    async def commit_and_look(redis, workflow_id, source, tasks):
        seen["tasks"] = {t["id"]: await redis.hget(run_graph.TASK_WORKFLOW_INDEX, t["id"].encode()) for t in tasks}
        seen["shard"] = await redis.hget(b"{shard:0}:index:workflow_shards", workflow_id.encode())
        return await real_commit(redis, workflow_id, source, tasks)
    monkeypatch.setattr(commits, "commit_definition", commit_and_look)
    wf = "workflow-order-test"
    try:
        await worker.process_message("workflow:load", "1-0", {
            "workflow_id": wf, "workflow": json.dumps({"name": "order", "tasks": [py("a", "result = 1"),
                                                                              py("b", "result = 2")]})})
    finally:
        await worker.redis.flushdb()
        await worker.redis.aclose()
    assert seen["tasks"] and all(v == wf.encode() for v in seen["tasks"].values()), seen
    assert seen["shard"] is not None
