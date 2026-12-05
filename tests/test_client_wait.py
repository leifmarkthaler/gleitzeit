"""wait_for_workflow_async reports every way a run can end (against `gleitzeit serve`)."""

import asyncio

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import py

pytestmark = pytest.mark.api


async def watch(client, workflow_id, timeout=30):
    """(which callback fired, its event) - or a TimeoutError if none did."""
    fired = asyncio.get_running_loop().create_future()
    task = await client.wait_for_workflow_async(
        workflow_id,
        on_complete=lambda e: fired.done() or fired.set_result(("complete", e)),
        on_failure=lambda e: fired.done() or fired.set_result(("failure", e)))
    try:
        return await asyncio.wait_for(fired, timeout)
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_a_run_that_already_ended_with_failures_is_reported_as_complete():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "wait-done", "tasks": [
            py("bad", "raise ValueError('no')"),
            py("after", "result = 1", deps=["bad"], join="all_done")]})).workflow_id
        await c.wait_for_workflow(wf, timeout=30)
        kind, event = await watch(c, wf)
    assert kind == "complete" and event["data"]["status"] == "completed_with_failures"


@pytest.mark.asyncio
async def test_a_cancelled_run_ends_the_wait():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "wait-cancel", "tasks": [
            py("slow", "import time\ntime.sleep(30)\nresult = 1")]})).workflow_id
        waiting = asyncio.create_task(watch(c, wf, timeout=25))
        await asyncio.sleep(2)
        await c.cancel_workflow(wf)
        kind, event = await waiting
    assert kind == "failure" and "cancelled" in (event.get("event_type", "") + str(event.get("data")))


@pytest.mark.asyncio
async def test_watch_multiple_workflows_sees_cancelled_and_already_ended_runs():
    """It reacted only to workflow:completed / workflow:failed events: a run
    that was cancelled or had ended before it subscribed ran into the timeout."""
    async with GleitzeitClient(API_URL) as c:
        done = (await c.submit_workflow({"name": "watch-done", "tasks": [py("a", "result = 1")]})).workflow_id
        await c.wait_for_workflow(done, timeout=30)
        slow = (await c.submit_workflow({"name": "watch-cancel", "tasks": [
            py("slow", "import time\ntime.sleep(30)\nresult = 1")]})).workflow_id
        failed_ids = []
        watching = asyncio.create_task(c.watch_multiple_workflows(
            [done, slow], on_workflow_failed=lambda wid, e: failed_ids.append(wid), timeout=25))
        await asyncio.sleep(2)
        await c.cancel_workflow(slow)
        summary = await asyncio.wait_for(watching, 30)
    assert summary["workflow_ids"] == {"completed": [done], "failed": [slow], "timeout": []}
    assert failed_ids == [slow]


@pytest.mark.asyncio
async def test_wait_for_task_ws_ends_on_a_cancelled_task():
    """It waited for task:completed / task:failed only: a cancelled task ran into the timeout."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "task-ws-cancel", "tasks": [
            py("slow", "import time\ntime.sleep(30)\nresult = 1"),
            py("other", "import time\ntime.sleep(3)\nresult = 1")]})).workflow_id
        await asyncio.sleep(1)
        task_id = next(t["task_id"] for t in await c.get_workflow_tasks(wf) if t.get("name") == "slow")
        failures = []
        waiting = asyncio.create_task(c.wait_for_task_ws(task_id, wf, on_failure=failures.append, timeout=25))
        await asyncio.sleep(1)
        await c.cancel_task(task_id, wf)
        event = await asyncio.wait_for(waiting, 30)
        assert event["event_type"] == "task:cancelled" and failures == [event]

        # ... and it is in the run's events (a user cancel recorded none),
        # found by either spelling of the type
        await c.wait_for_workflow(wf, timeout=30)
        for spelling in ("task:cancelled", "task_cancelled"):
            events = await c.get_workflow_events_history(wf, event_types=[spelling])
            assert [e["data"].get("reason") for e in events] == ["user_requested"], spelling


@pytest.mark.asyncio
async def test_event_type_filter_matches_both_spellings():
    """Events made from a task's state are named task_completed, the stored ones
    task:completed - a filter for one of them used to miss the other."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "events-filter", "tasks": [py("a", "result = 1")]})).workflow_id
        await c.wait_for_workflow(wf, timeout=30)
        everything = await c.get_workflow_events_history(wf, limit=500)
        completed = [e for e in everything if e["type"] in ("task:completed", "task_completed")]
        assert completed
        for spelling in ("task:completed", "task_completed"):
            got = await c.get_workflow_events_history(wf, event_types=[spelling], limit=500)
            assert len(got) == len(completed), spelling

