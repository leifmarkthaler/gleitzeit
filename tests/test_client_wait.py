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
