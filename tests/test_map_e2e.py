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
        for _ in range(40):          # the run is failed a moment before its dependents are marked blocked
            _, tasks = await finish(c, wf)
            if tasks["after"]["status"] == "blocked":
                break
            await asyncio.sleep(0.25)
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


# ---------------------------------------------------------------- several tasks per item (a body)

def body_map(name, items, body, deps=(), **extra):
    return {"name": name, "depends_on": list(deps), "map": items, "tasks": body, **extra}


def step(name, code, deps=(), **inputs):
    return {"name": name, "type": "python", "depends_on": list(deps),
            "params": {"code": code, "inputs": inputs}}


@pytest.mark.asyncio
async def test_a_body_per_item():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "body", "tasks": [
            py("topic", "result = 'spine'"),
            py("questions", "result = ['causes', 'treatment']"),
            body_map("per_question", "${questions}", [
                step("research", "result = {'notes': inputs['t'] + '/' + inputs['q']}", t="${topic}", q="${item}"),
                step("write", "result = inputs['n'].upper() + str(inputs['i'])", ["research"],
                     n="${research.notes}", i="${item_index}"),
            ], deps=["questions", "topic"]),
            py("report", "result = inputs['per_question']", deps=["per_question"]),
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=40)
        history = await c.get_workflow_history(wf, verify=True)
        graph = await c.get_workflow_graph(wf)
    assert status == "completed"
    assert tasks["report"]["result"] == ["SPINE/CAUSES0", "SPINE/TREATMENT1"]     # the final tasks, in item order
    assert history["verified"] and history["versions"][1]["tasks"] == ["research[0]", "write[0]", "research[1]", "write[1]"]
    # 2 items, 4 tasks - `items` counted the tasks ("4 item(s)" in the UI)
    assert history["versions"][1]["cause"] == {"kind": "map", "task": "per_question", "items": 2, "tasks": 4,
                                               "after": history["versions"][1]["cause"]["after"]}
    nodes = {t["name"]: t for t in graph["tasks"]}
    assert nodes["write[1]"]["depends_on"] == ["research[1]"]
    assert nodes["research[0]"]["depends_on"] == ["questions", "topic"]       # the map's inputs
    assert nodes["write[0]"]["scope"] == [{"kind": "map", "task": "per_question", "item_index": 0}]


@pytest.mark.asyncio
async def test_a_body_with_zero_items_and_a_replay():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "body-replay", "tasks": [
            body_map("each", [1, 2], [step("double", "result = inputs['v'] * 2", v="${item}"),
                                      step("plus", "result = inputs['d'] + 1", ["double"], d="${double}")]),
            py("none", "result = []"),
            body_map("empty", "${none}", [step("never", "result = 1")], deps=["none"]),
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=40)
        assert status == "completed" and tasks["each"]["result"] == [3, 5] and tasks["empty"]["result"] == []
        new = (await c.replay_workflow(wf))["workflow_id"]
        status, tasks = await finish(c, new, timeout=40)
    assert status == "completed" and tasks["each"]["result"] == [3, 5]


@pytest.mark.asyncio
async def test_cancel_remaining_stops_every_task_of_the_other_items():
    # two items: with two execution workers one stays free for finish[0] - the
    # race is decided by an item's last task
    status, tasks = await run([
        body_map("race", [0.2, 5], [
            step("work", "import time; time.sleep(inputs['s']); result = inputs['s']", s="${item}"),
            step("finish", "result = inputs['w']", ["work"], w="${work}"),
        ], join="first_succeeded", cancel_remaining=True),
    ], timeout=30)
    assert tasks["race"]["result"] == [0.2, None]
    assert tasks["work[1]"]["status"] == tasks["finish[1]"]["status"] == "cancelled"
    assert status == "completed_with_skips"               # the cancels belong to the item


@pytest.mark.asyncio
async def test_a_failure_inside_an_item_stays_in_the_item():
    body = [step("work", "if inputs['v'] == 2: raise ValueError('no')\nresult = inputs['v']", v="${item}"),
            step("finish", "result = inputs['w'] * 10", ["work"], w="${work}")]
    status, tasks = await run([body_map("each", [1, 2, 3], body, join="all_done")], timeout=30)
    assert status == "completed_with_failures"
    assert tasks["each"]["result"] == [10, None, 30]
    assert tasks["work[1]"]["status"] == "failed" and tasks["finish[1]"]["status"] == "blocked"
    status, tasks = await run([body_map("each", [1, 2, 3], body)], timeout=30)        # not tolerated
    assert status == "failed"


@pytest.mark.parametrize("tasks,error", [
    ([body_map("a", [1], [step("x", "result = 1")]), body_map("b", [1], [step("x", "result = 1")])],
     "the name is used by a already"),
    ([body_map("a", [1], [step("x", "result = 1"), step("y", "result = 1")])], "exactly one final task"),
    ([py("z", "result = 1"), body_map("a", [1], [step("x", "result = 1", ["z"])])], "depends on 'z'"),
    ([body_map("a", [1], [{"name": "inner", "map": [1], "tasks": [step("x", "result = 1"), step("y", "result = 1")]}])],
     "exactly one final task"),                     # nesting is allowed - an inner body is validated too
    ([body_map("a", [1], [step("x", "result = 1")], method="python/execute")], "no method of its own"),
    ([body_map("a", [1], [step("x", "result = ${nope}")])], None),
])
def test_invalid_bodies_are_rejected(tasks, error):
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, warnings = asyncio.run(_check_workflow({"name": "bad-body", "tasks": tasks}))
    if error is None:                       # ${nope} is no task: a warning, as anywhere
        assert not errors and any("nope" in w for w in warnings), (errors, warnings)
    else:
        assert any(error in e for e in errors), errors


@pytest.mark.asyncio
async def test_a_map_whose_dependencies_finish_together_is_not_collected_early():
    """Two dependencies completing at once: one DependencyWorker expands the map,
    the other must not see 'expanded, no instances' and collect [] (a race)."""
    for _ in range(6):
        status, tasks = await run([
            py("a", "result = 'x'"), py("items", "result = [1, 2, 3]"),
            body_map("m", "${items}", [step("one", "result = inputs['i']", i="${item}"),
                                       step("two", "result = inputs['one'] * 2", ["one"])], deps=["a", "items"]),
            py("after", "result = inputs['m']", deps=["m"]),
        ], timeout=30)
        assert status == "completed" and tasks["after"]["result"] == [2, 4, 6], tasks.get("after")


@pytest.mark.asyncio
async def test_a_nested_map_that_is_not_the_last_body_task_finishes():
    """Its instances inherited item_final False from it (its place in the outer
    item) and were not counted - it stayed 'mapping' for good."""
    status, tasks = await run([
        body_map("outer", [1, 2], [
            {"name": "inner", "map": [10, 20], "type": "python",
             "params": {"code": "result = inputs['a'] * inputs['b']", "inputs": {"a": "${item}", "b": 2}}},
            step("sum_up", "result = sum(inputs['inner'])", ["inner"])]),
    ], timeout=30)
    assert status == "completed" and tasks["outer"]["result"] == [60, 60]


@pytest.mark.asyncio
async def test_routing_inside_a_map_item():
    """A planner whose subtasks differ in kind: each item runs only its branch."""
    route = lambda name, kind: {"name": name, "type": "validation", "params": {
        "conditions": [{"name": "kind", "expression": f"kind == '{kind}'"}], "context": "${item}",
        "on_failure": "skip"}}
    status, tasks = await run([
        py("plan", "result = [{'kind': 'a', 'v': 1}, {'kind': 'b', 'v': 2}]"),
        body_map("work", "${plan}", [
            route("is_a", "a"), route("is_b", "b"),
            step("do_a", "result = inputs['v'] * 10", ["is_a"], v="${item.v}"),
            step("do_b", "result = inputs['v'] * 100", ["is_b"], v="${item.v}"),
            {**step("done", "result = inputs.get('do_a') or inputs.get('do_b')", ["do_a", "do_b"]),
             "join": "any_succeeded"}], deps=["plan"], join="all_done"),
    ], timeout=30)
    assert status == "completed_with_skips" and tasks["work"]["result"] == [10, 200]
    assert tasks["do_b[0]"]["status"] == "skipped" and tasks["do_a[1]"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_a_nested_map_over_the_outer_item():
    """`map: ${item}` in a map's body: the outer element (a list) is the nested
    map's list - also a field of it (`${item.words}`). It used to be refused at
    submit ("map takes its items from 'item' - add depends_on: [item]")."""
    status, tasks = await run([
        py("groups", "result = [{'words': ['a', 'b']}, {'words': ['c']}]"),
        {"name": "outer", "depends_on": ["groups"], "map": "${groups}", "max_items": 5, "tasks": [
            {"name": "inner", "map": "${item.words}", "max_items": 5, "type": "python",
             "params": {"code": "result = inputs['w'].upper()", "inputs": {"w": "${item}"}}}]},
        py("lists", "result = [[1, 2], [3]]"),
        {"name": "sums", "depends_on": ["lists"], "map": "${lists}", "max_items": 5, "tasks": [
            {"name": "each", "map": "${item}", "max_items": 5, "type": "python",
             "params": {"code": "result = inputs['n'] * 10", "inputs": {"n": "${item}"}}}]},
    ], timeout=60)
    assert status == "completed", {k: v.get("error") for k, v in tasks.items() if v.get("error")}
    assert tasks["outer"]["result"] == [["A", "B"], ["C"]]
    assert tasks["sums"]["result"] == [[10, 20], [30]]
