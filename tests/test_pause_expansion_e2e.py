"""A map or loop that becomes ready while its run is paused still expands - after the resume.

Through `gleitzeit serve` in the isolated stack. A task whose completion makes a map or a loop step
ready finishes while the run is paused: the expansion is committed then (its instances are not sent
- a pause stops starts), and the resume sends them. It used to be refused as if the run had
finished: the map stayed `mapping` with no items and the run never ended.

Three shapes: a map over a task's result, a loop's next iteration, and a map inside a loop body
after a routing task. Each waits for the task to be recorded completed while paused, then resumes,
and requires the run to complete with every item - a run that merely stops changing is no success.
"""

import asyncio

import pytest

import gleitzeit as gz
from conftest import API_URL
from gleitzeit.client import GleitzeitClient
from pause_ready import cancel_after_failure, completed_while_paused, until_pausable_with

pytestmark = pytest.mark.api


@gz.task
def slow_list():
    import time
    time.sleep(4)
    return [1, 2]


@gz.task
def times_ten(item):
    return item * 10


@gz.task
def slow_step(previous):
    import time
    time.sleep(4)
    return (previous or 0) + 1


@gz.task
def slow_route(moment):
    import time
    time.sleep(4)
    return [f"moment {moment} a", f"moment {moment} b"]


@gz.task
def act(item):
    return item.upper()


@gz.workflow
def mapped():
    gz.map(times_ten, slow_list(name="source"), name="tens")


@gz.workflow
def looped():
    gz.loop(lambda previous: slow_step(previous, name="step"), start=0, max_iterations=2, name="steps")


@gz.workflow
def map_in_loop():
    gz.loop(lambda previous: gz.map(act, slow_route(gz.iteration, name="route"), name="acts"),
            max_iterations=2, name="moments")


async def _task_status(c, wf, name):
    for t in await c.get_workflow_tasks(wf):
        t = t if isinstance(t, dict) else t.__dict__
        if t["name"] == name:
            return t.get("status")
    return None


async def _pause_until_done_then_resume(flow, waits_for):
    async with GleitzeitClient(API_URL) as c:
        wf = flow.submit(api_url=API_URL)
        try:
            # started (running) and still running, in a pausable run - not merely a run that reads running
            await until_pausable_with(c, wf, waits_for, "running")
            await c.pause_workflow(wf, reason="pause expansion test")
            for _ in range(300):                                    # the task finishes while paused
                if await _task_status(c, wf, waits_for) == "completed":
                    break
                await asyncio.sleep(0.1)
            assert await _task_status(c, wf, waits_for) == "completed"
            await completed_while_paused(c, wf, waits_for)
            await asyncio.sleep(1.5)                                # its completion is handled while paused
            assert (await c.get_workflow_status(wf)).status == "paused"
        except BaseException:
            await cancel_after_failure(c, wf)
            raise
        await c.resume_workflow(wf, by="pause expansion test")
        final = await c.wait_for_workflow(wf, timeout=90)
        tasks = {(t if isinstance(t, dict) else t.__dict__)["name"]: (t if isinstance(t, dict) else t.__dict__)
                 for t in await c.get_workflow_tasks(wf)}
        return final.status, tasks


def test_a_map_whose_list_is_finished_during_a_pause_expands_after_the_resume():
    status, tasks = asyncio.run(_pause_until_done_then_resume(mapped, "source"))
    assert status == "completed"
    assert tasks["tens[0]"]["status"] == "completed" and tasks["tens[1]"]["status"] == "completed"


def test_a_loop_step_reached_during_a_pause_runs_after_the_resume():
    status, tasks = asyncio.run(_pause_until_done_then_resume(looped, "step#1"))
    assert status == "completed"
    assert tasks["step#2"]["status"] == "completed"


def test_a_map_inside_a_loop_body_after_a_routing_task_finished_during_a_pause():
    status, tasks = asyncio.run(_pause_until_done_then_resume(map_in_loop, "route#1"))
    assert status == "completed"
    done = sorted(k for k, t in tasks.items() if k.startswith("acts") and "[" in k and t["status"] == "completed")
    assert len(done) == 4, sorted(tasks)                       # two items in each of two iterations
