"""Map: one task per item (core/mapping.py), end to end."""

import asyncio

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import finish, py, run

pytestmark = pytest.mark.api


def mapped(id_, code, deps=(), items=None, max_items=10, **extra):
    """A python map task; the element arrives as inputs['item'], its position as inputs['index']."""
    return {"name": id_, "type": "python", "depends_on": list(deps), "map": items, "max_items": max_items,
            "params": {"code": code, "inputs": {"item": "${item}", "index": "${item_index}"}}, **extra}


@pytest.mark.asyncio
async def test_one_task_per_item_and_a_collector():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "map", "tasks": [
            py("find", "result = [{'n': 1}, {'n': 2}, {'n': 3}]"),
            mapped("square", "result = inputs['item']['n'] ** 2 + inputs['index'] / 10",
                   deps=["find"], items="${find}"),
            py("total", "result = sum(inputs['square'])", deps=["square"]),
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=40)
        history = await c.get_workflow_history(wf, verify=True)
        graph = await c.get_workflow_graph(wf)
    nodes = {t["name"]: t for t in graph["tasks"]}
    assert nodes["square[1]"]["scope"] == [{"kind": "map", "task": "square", "item_index": 1}]
    assert status == "completed"
    assert tasks["square"]["result"] == [1.0, 4.1, 9.2]                  # item order
    assert tasks["total"]["result"] == pytest.approx(14.3)
    assert [tasks[f"square[{i}]"]["result"] for i in range(3)] == [1.0, 4.1, 9.2]
    assert history["verified"] and [v["cause"]["kind"] for v in history["versions"]] == ["submitted", "map"]
    assert history["versions"][1]["cause"] == {"kind": "map", "task": "square", "items": 3, "after": "find"}
    assert history["versions"][1]["tasks"] == ["square[0]", "square[1]", "square[2]"]


@pytest.mark.asyncio
async def test_a_field_of_a_result_and_text_in_a_shell_command():
    status, tasks = await run([
        py("find", "result = {'docs': ['alpha', 'beta']}"),
        {"name": "shout", "type": "shell", "depends_on": ["find"], "map": "${find.docs}", "max_items": 5,
         "params": {"command": "echo", "args": ["Summarise ${item} (#${item_index})"]}},
    ], timeout=40)
    assert status == "completed"
    assert [r["stdout"].strip() for r in tasks["shout"]["result"]] == ["Summarise alpha (#0)", "Summarise beta (#1)"]


@pytest.mark.asyncio
async def test_a_literal_list_and_zero_items():
    status, tasks = await run([
        mapped("lit", "result = inputs['item'] * 2", items=[1, 2, 3]),
        py("none", "result = []"),
        mapped("empty", "result = 1", deps=["none"], items="${none}"),
        py("after", "result = [inputs['lit'], inputs['empty']]", deps=["lit", "empty"]),
    ], timeout=40)
    assert status == "completed"
    assert tasks["after"]["result"] == [[2, 4, 6], []]


@pytest.mark.asyncio
async def test_more_items_than_max_items_fails_the_map():
    status, tasks = await run([
        py("find", "result = list(range(5))"),
        mapped("each", "result = 1", deps=["find"], items="${find}", max_items=3),
    ], timeout=40)
    assert status == "failed"
    assert tasks["each"]["status"] == "failed" and "5 items, max_items is 3" in tasks["each"]["error"]
    assert not any(k.startswith("each[") for k in tasks)


@pytest.mark.asyncio
async def test_a_tolerant_join_collects_none_for_a_failed_item():
    status, tasks = await run([
        mapped("each", "if inputs['item'] == 2: raise ValueError('bad item')\nresult = inputs['item']",
               items=[1, 2, 3], join="all_done"),
    ], timeout=40)
    assert status == "completed_with_failures"
    assert tasks["each"]["result"] == [1, None, 3] and tasks["each[1]"]["status"] == "failed"


@pytest.mark.asyncio
async def test_first_succeeded_map_stops_the_other_items():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "race", "tasks": [
            mapped("ask", "import time; time.sleep(inputs['item']); result = inputs['item']",
                   items=[0.5, 6, 6], join="first_succeeded", cancel_remaining=True),
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=30)
    assert status == "completed_with_skips"
    assert tasks["ask"]["result"] == [0.5, None, None]
    assert tasks["ask[1]"]["status"] == tasks["ask[2]"]["status"] == "cancelled"


@pytest.mark.parametrize("task,error", [
    ({"name": "m", "type": "python", "map": [1], "max_items": 0, "params": {"code": "result = 1"}}, "max_items must be"),
    ({"name": "m", "type": "python", "map": "${a}", "max_items": 3, "params": {"code": "result = 1"}}, "add depends_on: [a]"),
    ({"name": "m", "type": "python", "map": "a", "max_items": 3, "params": {"code": "result = 1"}}, "map must be a reference"),
    ({"name": "m", "type": "python", "map": [1, 2, 3], "max_items": 2, "params": {"code": "result = 1"}}, "3 items, max_items is 2"),
    ({"name": "m[1]", "type": "python", "map": [1], "max_items": 2, "params": {"code": "result = 1"}}, "reserved"),
])
def test_invalid_maps_are_rejected(task, error):
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, _ = asyncio.run(_check_workflow({"name": "bad-map", "tasks": [py("a", "result = [1]"), task]}))
    assert any(error in e for e in errors), errors


def test_item_references_in_a_map_are_not_flagged():
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, warnings = asyncio.run(_check_workflow({"name": "ok-map", "tasks": [
        py("a", "result = [1]"),
        {"name": "m", "type": "shell", "depends_on": ["a"], "map": "${a}", "max_items": 3,
         "params": {"command": "echo", "args": ["${item} ${item_index} ${item.x}"]}}]}))
    assert not errors and not warnings, (errors, warnings)


@pytest.mark.asyncio
async def test_resume_retries_a_failed_item_and_collects(tmp_path):
    from test_e2e import _resumed, _wait_status
    marker = tmp_path / "ready"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "map-resume", "tasks": [
            mapped("each", f"import pathlib\nif inputs['item'] == 2 and not pathlib.Path({str(marker)!r}).exists():"
                           f"\n    raise ValueError('not yet')\nresult = inputs['item'] * 10", items=[1, 2, 3]),
            py("after", "result = sum(inputs['each'])", deps=["each"]),
        ]})).workflow_id
        await _wait_status(c, wf, "failed")
        _, tasks = await finish(c, wf)
        assert tasks["each[1]"]["status"] == "failed" and tasks["after"]["status"] == "blocked"
        marker.write_text("x")
        await c.retry_task(tasks["each[1]"]["task_id"])
        await _resumed(c, wf)
        status, tasks = await finish(c, wf, timeout=30)
    assert status == "completed"
    assert tasks["each"]["result"] == [10, 20, 30] and tasks["after"]["result"] == 60



@pytest.mark.asyncio
async def test_max_items_defaults_to_100():
    def wf(n):
        return [py("src", f"result = list(range({n}))"),
                {"name": "each", "type": "shell", "depends_on": ["src"], "map": "${src}",
                 "params": {"command": "true", "args": ["${item}"]}}]
    status, tasks = await run(wf(100), timeout=120)
    assert status == "completed" and len(tasks["each"]["result"]) == 100
    status, tasks = await run(wf(101), timeout=120)
    assert status == "failed" and "101 items, max_items is 100 (the default" in tasks["each"]["error"]
