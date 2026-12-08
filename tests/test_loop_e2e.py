"""Loops with a limit (core/loops.py), end to end."""

import asyncio

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import finish, py, run

pytestmark = pytest.mark.api


def body_py(id_, code, deps=(), **inputs):
    return {"name": id_, "type": "python", "depends_on": list(deps), "params": {"code": code, "inputs": inputs}}


def improve_loop(until="critique.approved == True", max_iterations=5, on_limit=None, approve_at=3):
    loop = {"start": "${draft}", "max_iterations": max_iterations, "until": until, "tasks": [
        body_py("critique", f"result = {{'approved': len(inputs['text']) >= {approve_at}, 'round': inputs['n']}}",
                text="${previous}", n="${iteration}"),
        body_py("revise", "result = inputs['text'] + '+'", ["critique"], text="${previous}", notes="${critique}"),
    ]}
    if on_limit:
        loop["on_limit"] = on_limit
    return {"name": "improve", "depends_on": ["draft"], "loop": loop}


@pytest.mark.asyncio
async def test_revise_until_approved():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "loop", "tasks": [
            py("draft", "result = 'a'"),
            improve_loop(approve_at=3),
            py("publish", "result = inputs['improve'] + '!'", deps=["improve"]),
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=60)
        history = await c.get_workflow_history(wf, verify=True)
        graph = await c.get_workflow_graph(wf)
    # 'a' -> critique#1 (len 1, no) -> revise#1 'a+' -> critique#2 (no) -> revise#2 'a++'
    #     -> critique#3 (len 3, approved) -> revise#3 'a+++' -> until met
    assert status == "completed"
    assert tasks["improve"]["result"] == "a+++" and tasks["publish"]["result"] == "a+++!"
    assert [tasks[f"critique#{i}"]["result"]["round"] for i in (1, 2, 3)] == [1, 2, 3]
    assert "critique#4" not in tasks
    assert history["verified"]
    assert [(v["cause"]["kind"], v["cause"].get("iteration")) for v in history["versions"]] == \
        [("submitted", None), ("loop", 1), ("loop", 2), ("loop", 3)]
    assert history["versions"][2]["tasks"] == ["critique#2", "revise#2"]
    # the audit trail: why each iteration exists, and where each node belongs
    assert [v["cause"].get("after") for v in history["versions"][1:]] == ["draft", "revise#1", "revise#2"]
    nodes = {t["name"]: t for t in graph["tasks"]}
    assert nodes["critique#2"]["scope"] == [{"kind": "loop", "task": "improve", "iteration": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize("on_limit,expected", [(None, "completed_with_warnings"), ("fail", "failed")])
async def test_the_limit(on_limit, expected):
    """At max_iterations with `until` not met: on_limit complete (the default)
    keeps the last result - and the run says it is not the awaited one
    (completed_with_warnings; it used to be plain completed)."""
    status, tasks = await run([py("draft", "result = 'a'"),
                               improve_loop(max_iterations=2, on_limit=on_limit, approve_at=99)], timeout=60)
    assert status == expected
    assert "critique#2" in tasks and "critique#3" not in tasks
    if expected == "completed_with_warnings":
        assert tasks["improve"]["result"] == "a++"                 # the last iteration's result
    else:
        assert "not met after 2 iterations" in tasks["improve"]["error"]


@pytest.mark.asyncio
async def test_a_literal_start_and_no_until():
    status, tasks = await run([
        {"name": "count", "loop": {"start": 10, "max_iterations": 3, "tasks": [
            body_py("step", "result = inputs['v'] + inputs['i']", v="${previous}", i="${iteration}")]}},
    ], timeout=60)
    assert status == "completed"
    assert tasks["count"]["result"] == 16                          # 10+1, +2, +3


@pytest.mark.asyncio
async def test_a_failure_in_the_body_fails_the_run():
    status, tasks = await run([
        {"name": "l", "loop": {"max_iterations": 3, "tasks": [
            body_py("step", "if inputs['i'] == 2: raise ValueError('no')\nresult = 1", i="${iteration}")]}},
        py("after", "result = 1", deps=["l"]),
    ], timeout=60)
    assert status == "failed"
    assert tasks["step#2"]["status"] == "failed" and tasks["after"]["status"] == "blocked"
    assert "step#3" not in tasks


@pytest.mark.asyncio
async def test_an_until_that_cannot_be_evaluated_fails_the_loop():
    status, tasks = await run([
        {"name": "l", "loop": {"max_iterations": 3, "until": "nope.x == 1", "tasks": [body_py("step", "result = 1")]}},
    ], timeout=60)
    assert status == "failed" and "could not be evaluated" in tasks["l"]["error"]


@pytest.mark.parametrize("change,error", [
    (lambda l: l["loop"].pop("max_iterations"), "needs max_iterations"),
    (lambda l: l["loop"]["tasks"].append(body_py("extra", "result = 1")), "exactly one final task"),
    (lambda l: l.update(depends_on=[]), "add depends_on: [draft]"),
    (lambda l: l["loop"].update(on_limit="explode"), "on_limit must be"),
    (lambda l: l["loop"]["tasks"][0].update(name="draft"), "has a task 'draft' already"),
    (lambda l: l["loop"]["tasks"][0]["params"].update(code="result = ${revise}"), "does not depend on"),
    (lambda l: l.update(join="all_done"), "join is not supported"),
])
def test_invalid_loops_are_rejected(change, error):
    from gleitzeit.api.routes.workflows import _check_workflow
    loop = improve_loop()
    change(loop)
    _, errors, _ = asyncio.run(_check_workflow({"name": "bad-loop", "tasks": [py("draft", "result = 'a'"), loop]}))
    assert any(error in e for e in errors), errors


def test_a_valid_loop_has_no_findings():
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, warnings = asyncio.run(_check_workflow({"name": "ok-loop", "tasks": [
        py("draft", "result = 'a'"), improve_loop(), py("after", "result = 1", deps=["improve"])]}))
    assert not errors and not warnings, (errors, warnings)


@pytest.mark.asyncio
async def test_resume_retries_a_failed_iteration_and_continues(tmp_path):
    from test_e2e import _resumed, _wait_status
    marker = tmp_path / "ready"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "loop-resume", "tasks": [
            {"name": "l", "loop": {"start": 0, "max_iterations": 3, "tasks": [
                body_py("step", f"import pathlib\nif inputs['i'] == 2 and not pathlib.Path({str(marker)!r}).exists():"
                                f"\n    raise ValueError('not yet')\nresult = inputs['v'] + 1",
                        v="${previous}", i="${iteration}")]}},
            py("after", "result = inputs['l']", deps=["l"]),
        ]})).workflow_id
        await _wait_status(c, wf, "failed")
        _, tasks = await finish(c, wf)
        assert tasks["step#2"]["status"] == "failed" and "step#3" not in tasks
        marker.write_text("x")
        await c.retry_task(tasks["step#2"]["task_id"])
        await _resumed(c, wf)
        status, tasks = await finish(c, wf, timeout=30)
    assert status == "completed"
    assert tasks["l"]["result"] == 3 and tasks["after"]["result"] == 3



@pytest.mark.asyncio
async def test_a_workflow_with_a_loop_can_be_replayed():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "loop-replay", "tasks": [
            py("draft", "result = 'a'"), improve_loop(approve_at=2)]})).workflow_id
        status, tasks = await finish(c, wf, timeout=60)
        assert status == "completed" and tasks["improve"]["result"] == "a++"
        new = (await c.replay_workflow(wf))["workflow_id"]
        status, tasks = await finish(c, new, timeout=60)
    assert status == "completed" and tasks["improve"]["result"] == "a++"


# ---------------------------------------------------------------- nesting

@pytest.mark.asyncio
async def test_a_loop_in_every_map_item():
    status, tasks = await run([
        py("docs", "result = ['a', 'bbb']"),
        {"name": "per_doc", "depends_on": ["docs"], "map": "${docs}", "tasks": [
            body_py("draft", "result = inputs['d']", d="${item}"),
            {"name": "polish", "depends_on": ["draft"], "loop": {
                "start": "${draft}", "max_iterations": 5, "until": "len(grow) >= 4",
                "tasks": [body_py("grow", "result = inputs['p'] + '+'", p="${previous}")]}}]},
    ], timeout=60)
    assert status == "completed" and tasks["per_doc"]["result"] == ["a+++", "bbb+"]
    assert "grow[0]#3" in tasks and "grow[1]#2" not in tasks


@pytest.mark.asyncio
async def test_a_map_in_every_iteration_and_inputs_by_body_name():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "map-in-loop", "tasks": [
            {"name": "rounds", "loop": {"start": 1, "max_iterations": 3, "tasks": [
                {"name": "fan", "map": [1, 2], "type": "python",
                 "params": {"code": "result = inputs['x'] * inputs['p']", "inputs": {"x": "${item}", "p": "${previous}"}}},
                body_py("total", "result = sum(inputs['fan'])", ["fan"])]}}]})).workflow_id   # inputs['fan']
        status, tasks = await finish(c, wf, timeout=60)
        graph = await c.get_workflow_graph(wf)
        history = await c.get_workflow_history(wf, verify=True)
    assert status == "completed" and tasks["rounds"]["result"] == 27
    nodes = {t["name"]: t for t in graph["tasks"]}
    assert nodes["fan#2[1]"]["scope"] == [{"kind": "loop", "task": "rounds", "iteration": 2},
                                         {"kind": "map", "task": "fan#2", "item_index": 1}]
    assert history["verified"] and ("fan#2", 2) in [(v["cause"].get("task"), v["cause"].get("items"))
                                                     for v in history["versions"]]


@pytest.mark.asyncio
async def test_a_loop_in_a_loop():
    status, tasks = await run([
        {"name": "outer", "loop": {"start": 0, "max_iterations": 2, "tasks": [
            {"name": "inner", "loop": {"start": "${previous}", "max_iterations": 3,
                                       "tasks": [body_py("inc", "result = inputs['v'] + 1", v="${previous}")]}}]}},
    ], timeout=60)
    assert status == "completed" and tasks["outer"]["result"] == 6 and "inc#2#3" in tasks


@pytest.mark.asyncio
async def test_a_failure_deep_in_a_tolerant_map_item_stays_in_the_item():
    status, tasks = await run([
        {"name": "per_doc", "map": [1, 2], "join": "all_done", "tasks": [
            {"name": "polish", "loop": {"start": "${item}", "max_iterations": 2, "tasks": [
                body_py("step", "if inputs['v'] == 2: raise ValueError('no')\nresult = inputs['v'] * 10",
                        v="${previous}")]}}]},
    ], timeout=60)
    assert status == "completed_with_failures"
    assert tasks["per_doc"]["result"] == [100, None]
    assert tasks["step[1]#1"]["status"] == "failed"


def test_nesting_is_validated_and_limited():
    from gleitzeit.api.routes.workflows import _check_workflow
    level = lambda name, inner: {"name": name, "map": [1], "tasks": [inner]}
    deep = level("l1", level("l2", level("l3", level("l4", body_py("x", "result = 1")))))
    _, errors, _ = asyncio.run(_check_workflow({"name": "deep", "tasks": [deep]}))
    assert any("at most 3 levels" in e for e in errors), errors
    bad = {"name": "outer", "map": [1], "tasks": [
        {"name": "inner", "loop": {"max_iterations": 2, "tasks": [{"name": "t", "type": "teleport", "params": {}}]}}]}
    _, errors, _ = asyncio.run(_check_workflow({"name": "bad-inner", "tasks": [bad]}))
    assert any("teleport" in e for e in errors), errors


@pytest.mark.asyncio
async def test_routing_inside_a_loop_body():
    """An agent loop: each iteration runs only the chosen tool. The skipped
    tool used to skip the whole loop (it waited for every iteration task)."""
    use = lambda name, tool: {"name": name, "type": "validation", "depends_on": ["pick"], "params": {
        "conditions": [{"name": "tool", "expression": f"tool == '{tool}'"}], "context": "${pick}",
        "on_failure": "skip"}}
    status, tasks = await run([
        {"name": "agent", "loop": {"start": {"log": []}, "max_iterations": 5, "until": "len(log) >= 3", "tasks": [
            body_py("pick", "result = {'tool': 'a' if inputs['i'] % 2 else 'b'}", i="${iteration}"),
            use("use_a", "a"), use("use_b", "b"),
            body_py("tool_a", "result = 'A'", ["use_a"]),
            body_py("tool_b", "result = 'B'", ["use_b"]),
            {**body_py("observe", "result = {'log': inputs['s']['log'] + [inputs.get('tool_a') or inputs.get('tool_b')]}",
                       ["pick", "tool_a", "tool_b"], s="${previous}"), "join": "any_succeeded"}]}},
    ], timeout=60)
    assert status == "completed_with_skips" and tasks["agent"]["result"] == {"log": ["A", "B", "A"]}
    assert tasks["tool_b#1"]["status"] == "skipped" and tasks["tool_a#2"]["status"] == "skipped"
