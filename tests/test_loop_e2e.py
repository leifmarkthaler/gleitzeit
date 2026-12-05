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
@pytest.mark.parametrize("on_limit,expected", [(None, "completed"), ("fail", "failed")])
async def test_the_limit(on_limit, expected):
    status, tasks = await run([py("draft", "result = 'a'"),
                               improve_loop(max_iterations=2, on_limit=on_limit, approve_at=99)], timeout=60)
    assert status == expected
    assert "critique#2" in tasks and "critique#3" not in tasks
    if expected == "completed":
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
