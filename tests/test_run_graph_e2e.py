"""Adding tasks to a running run, and its history (core/commits.py), end to end."""

import asyncio

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import finish, py, sig

pytestmark = pytest.mark.api


async def _wait_for(c, wf, key, status="completed", timeout=20):
    for _ in range(timeout * 4):
        tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf)}
        if tasks.get(key, {}).get("status") == status:
            return tasks
        await asyncio.sleep(0.25)
    raise AssertionError(f"{key} did not become {status}")


@pytest.mark.asyncio
async def test_tasks_added_to_a_running_run_run_and_are_recorded():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "grow", "tasks": [
            py("a", "result = 10"),
            py("gate", "import time; time.sleep(4); result = 'open'"),
        ]})).workflow_id
        await _wait_for(c, wf, "a")
        added = await c.add_tasks(wf, [
            py("double", "result = inputs['a'] * 2", deps=["a"]),             # a is done: runs at once
            py("after_gate", "result = inputs['gate'] + '!'", deps=["gate"]),  # runs when gate completes
            py("chain", "result = inputs['double'] + 1", deps=["double"]),    # on another new task
        ], author="planner")
        assert added["version"] == 1 and [t["name"] for t in added["tasks"]] == ["double", "after_gate", "chain"]
        tasks = await _wait_for(c, wf, "double", timeout=5)
        assert tasks["gate"]["status"] != "completed"                         # it did not wait for the gate
        status, tasks = await finish(c, wf, timeout=30)
        history = await c.get_workflow_history(wf, verify=True)
        v0 = await c.get_workflow_graph(wf, version=0)
        head = await c.get_workflow_graph(wf)

    assert status == "completed"
    assert (tasks["double"]["result"], tasks["chain"]["result"], tasks["after_gate"]["result"]) == (20, 21, "open!")
    assert history["verified"] and history["problems"] == []
    versions = history["versions"]
    assert [v["version"] for v in versions] == [0, 1]
    assert versions[0]["cause"]["kind"] == "submitted" and sorted(versions[0]["tasks"]) == ["a", "gate"]
    assert versions[1]["cause"] == {"kind": "added", "author": "planner"}
    assert versions[1]["tasks"] == ["double", "after_gate", "chain"] and versions[1]["parent"] == versions[0]["commit"]
    assert [t["name"] for t in v0["tasks"]] == ["a", "gate"]
    by_key = {t["name"]: t for t in head["tasks"]}
    assert by_key["chain"]["depends_on"] == ["double"] and by_key["chain"]["origin"] == "added"
    assert by_key["chain"]["version"] == 1 and by_key["a"]["origin"] == "definition"


@pytest.mark.asyncio
async def test_an_added_task_can_release_a_waiting_run():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "stuck", "tasks": [
            sig("wait", "signal/wait", signal_name="add-test-go", timeout=30),
            py("then", "result = 'done'", deps=["wait"]),
        ]})).workflow_id
        for _ in range(40):
            if getattr(await c.get_workflow_status(wf), "status", None) == "waiting":
                break
            await asyncio.sleep(0.25)
        await c.add_tasks(wf, [sig("release", "signal/send", signal_name="add-test-go")], author="operator")
        status, tasks = await finish(c, wf, timeout=30)
    assert status == "completed" and tasks["then"]["result"] == "done"


@pytest.mark.asyncio
async def test_invalid_additions_are_refused_and_change_nothing():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "refuse", "tasks": [
            py("a", "result = 1"), py("slow", "import time; time.sleep(5); result = 2")]})).workflow_id
        await _wait_for(c, wf, "a")
        for tasks, error in [
            ([py("a", "result = 2")], "has a task 'a' already"),
            ([py("x", "result = 1", deps=["nope"])], "unknown task 'nope'"),
            ([py("x[1]", "result = 1")], "reserved"),
            ([py("x", "result = 1"), py("x", "result = 2")], "given twice"),
            ([{"name": "x", "type": "teleport", "params": {}}], "teleport"),
            ([{"name": "x", "type": "python", "params": {"code": "result = inputs['v']", "inputs": {"v": "${a}"}}}],
             "does not depend on 'a'"),
            ([{"name": "x", "type": "python", "depends_on": ["a"], "params": {"code": "result = ${a}"}}],
             "would make data part of the code"),                                   # audit 0.5.6, S6
            ([], "at least one task"),
        ]:
            with pytest.raises(Exception, match=error):
                await c.add_tasks(wf, tasks)
        assert len(await c.get_workflow_history(wf)) == 1                    # still only v0
        status, _ = await finish(c, wf, timeout=20)
        assert status == "completed"
        with pytest.raises(Exception, match="completed"):
            await c.add_tasks(wf, [py("late", "result = 1")])


@pytest.mark.asyncio
async def test_commits_are_backed_up_within_seconds():
    async with GleitzeitClient(API_URL) as c:
        metrics = await c._request("GET", "/system/metrics")
        if not metrics.get("history_backup", {}).get("enabled"):
            pytest.skip("archive disabled - no backup")
        wf = (await c.submit_workflow({"name": "backup", "tasks": [
            py("slow", "import time; time.sleep(3); result = 1")]})).workflow_id
        await asyncio.sleep(1)
        await c.add_tasks(wf, [py("more", "result = 2")], author="backup-test")
        backup = {}
        for _ in range(40):
            history = await c.get_workflow_history(wf, verify=True)
            backup = history["backup"]
            if backup.get("state") == "in_sync":
                break
            await asyncio.sleep(0.25)
        assert backup["state"] == "in_sync" and history["verified"]
        assert backup["backed_up_head"] == history["versions"][-1]["commit"]
        lag = (await c._request("GET", "/system/metrics"))["history_backup"]
        assert lag["waiting"] >= 0                  # all runs' - the suite's other processes write too
        await finish(c, wf, timeout=20)


PLANNER = """
import asyncio
from gleitzeit.client import GleitzeitClient

steps = inputs['topics']                     # the plan: one task per topic, then a summary
tasks = [{"name": f"research_{t}", "type": "python", "params": {"code": f"result = '{t}: done'"}} for t in steps]
tasks.append({"name": "summary", "type": "python", "depends_on": [f"research_{t}" for t in steps],
              "params": {"code": "result = sorted(v for k, v in inputs.items() if k.startswith('research_'))"}})

async def add():
    async with GleitzeitClient() as client:
        return await client.add_tasks(inputs['run'], tasks, author="planner")

added = asyncio.run(add())
result = [t["name"] for t in added["tasks"]]
"""


@pytest.mark.asyncio
async def test_a_planner_task_extends_its_own_run():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "planner", "tasks": [
            {"name": "plan", "type": "python",
             "params": {"code": PLANNER, "inputs": {"run": "${workflow.id}", "topics": ["a", "b"]}}},
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=40)
        history = await c.get_workflow_history(wf)
    assert status == "completed"
    assert tasks["plan"]["result"] == ["research_a", "research_b", "summary"]
    assert tasks["summary"]["result"] == ["a: done", "b: done"]
    assert history[1]["cause"] == {"kind": "added", "author": "planner"}


@pytest.mark.asyncio
async def test_workflow_id_and_name_in_parameters():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "who-am-i", "tasks": [
            {"name": "me", "type": "shell", "params": {"command": "echo", "args": ["${workflow.id} ${workflow.name}"]}}]})).workflow_id
        status, tasks = await finish(c, wf, timeout=20)
    assert status == "completed" and tasks["me"]["result"]["stdout"].strip() == f"{wf} who-am-i"


def test_unknown_workflow_fields_are_rejected():
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, warnings = asyncio.run(_check_workflow({"name": "w", "tasks": [
        {"name": "a", "type": "shell", "params": {"command": "echo", "args": ["${workflow.owner}"]}},
        {"name": "b", "type": "shell", "params": {"command": "echo", "args": ["${workflow.id}"]}}]}))
    assert any("${workflow.owner}" in e for e in errors) and not warnings, (errors, warnings)


@pytest.mark.asyncio
async def test_tasks_can_be_added_while_a_loop_runs():
    """A running loop's instances (step#1, next#1, ...) are in the graph the added
    tasks are validated with; checking the loop's body used to build a made-up
    first round beside them - same names - and refused the tasks ("uses
    ${next#1} but does not depend on 'next#1'"): an agent loop could not be
    extended from outside."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "loop-add", "tasks": [
            {"name": "work", "loop": {"start": {"n": 0}, "tasks": [
                py("step", "import time; time.sleep(1); result = 1"),
                py("next", "", ["step"], params={"inputs": {"state": "${previous}"},
                                                  "code": "result = {'n': inputs['state']['n'] + 1}"}),
             ], "until": "n >= 4", "max_iterations": 5}}]})).workflow_id
        await asyncio.sleep(3)                                          # round 2 or 3 is running
        added = await c.add_tasks(wf, [py("extra", "result = inputs['next#1']['n'] + 10", deps=["next#1"])],
                                  author="test")
        status, tasks = await finish(c, wf, 60)
    assert added["version"] >= 1 and status == "completed"
    assert tasks["extra"]["result"] == 11 and tasks["work"]["status"] == "completed"


@pytest.mark.asyncio
async def test_tasks_can_be_added_while_a_map_runs():
    """The same for a map: its items (each[0], ...) exist while it runs."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "map-add", "tasks": [
            py("items", "result = [1, 2, 3]"),
            {"name": "each", "type": "python", "depends_on": ["items"], "map": "${items}",
             "params": {"code": "import time; time.sleep(2); result = inputs['n'] * 10", "inputs": {"n": "${item}"}}},
        ]})).workflow_id
        await asyncio.sleep(1.5)                                        # the items are running
        await c.add_tasks(wf, [py("total", "result = sum(inputs['each'])", deps=["each"])], author="test")
        status, tasks = await finish(c, wf, 60)
    assert status == "completed" and tasks["total"]["result"] == 60



@pytest.mark.asyncio
async def test_an_addition_cannot_cancel_the_runs_own_tasks():
    """Audit 0.5.6, A1: an added task with `join: first_succeeded,
    cancel_remaining: true` on existing tasks cancelled a running analysis."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "no-cancel-by-addition", "tasks": [
            py("plan", "result = 1"), py("long_analysis", "import time; time.sleep(3); result = 2")]})).workflow_id
        for _ in range(80):                                         # additions: to a running run
            if (await c.get_workflow_status(wf)).status in ("running", "waiting"):
                break
            await asyncio.sleep(0.25)
        with pytest.raises(Exception) as refused:
            await c.add_tasks(wf, [{"name": "x", "type": "python", "depends_on": ["plan", "long_analysis"],
                                    "join": "first_succeeded", "cancel_remaining": True,
                                    "params": {"code": "result = 3"}}])
        status, tasks = await finish(c, wf)
    assert "cancel_remaining on tasks the run has already" in str(refused.value)
    assert status == "completed" and tasks["long_analysis"]["status"] == "completed"


@pytest.mark.asyncio
async def test_an_add_retried_after_an_error_is_still_decided():
    """Audit 0.5.6, A3: the add committed its tasks, then failed before
    indexing and announcing them; the client's retry found them "already"
    there and returned - they were never decided, the run never finished."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.api.routes.workflows import _check_added_tasks
    from gleitzeit.core import commits, run_graph
    added = [py("late", "result = inputs['first'] + 1", ["first"])]
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "add-retried", "tasks": [
            py("first", "result = 1"),
            {"name": "hold", "type": "signal", "method": "signal/wait", "params": {"signal_name": "go", "timeout": 60}},
        ]})).workflow_id
        r = aioredis.from_url(REDIS_URL)
        try:                                     # the first add: committed, then the API failed
            for _ in range(80):
                if (await c.get_workflow_status(wf)).status in ("running", "waiting"):
                    break
                await asyncio.sleep(0.25)
            parent = await commits.ensure_definition_commit(r, wf)
            graph = await run_graph.load(r, wf)
            tasks, errors, _ = await _check_added_tasks(wf, graph, added, [], [])
            assert not errors
            await commits.commit_nodes(r, wf, parent, tasks, {"kind": "added", "author": "test"})
        finally:
            await r.aclose()
        retried = await c.add_tasks(wf, added)                      # the client's retry
        await c.send_signal(wf, "go", {})
        status, result = await finish(c, wf)
    assert retried["already"] == ["late"]
    assert status == "completed" and result["late"]["result"] == 2


@pytest.mark.asyncio
async def test_an_added_tolerant_task_does_not_absorb_a_failure_of_the_definition():
    """What the definition's own tasks may fail is the definition's to say: an
    added `all_done` task on a definition leaf that then failed ended the run
    completed_with_failures instead of failed (audit 0.5.6, A1). The agent's own
    pattern - its added subtasks may fail, its added summary tolerates them -
    still ends completed_with_failures."""
    slow_fail = "import time; time.sleep(3); raise RuntimeError('x failed')"
    async with GleitzeitClient(API_URL) as c:
        own = (await c.submit_workflow({"name": "absorb-definition", "tasks": [
            py("x", slow_fail, retry={"max_attempts": 1}),
        ]})).workflow_id
        agent = (await c.submit_workflow({"name": "absorb-added", "tasks": [
            py("hold", "import time; time.sleep(3); result = 1"),
        ]})).workflow_id
        for wf in (own, agent):
            for _ in range(40):
                if (await c.get_workflow_status(wf)).status == "running":
                    break
                await asyncio.sleep(0.25)
        await c.add_tasks(own, [py("summary", "result = 'done'", ["x"], join="all_done")])
        await c.add_tasks(agent, [
            py("sub", "raise RuntimeError('sub failed')", retry={"max_attempts": 1}),
            py("sum", "result = 'done'", ["sub"], join="all_done"),
        ])
        status_own, tasks_own = await finish(c, own, timeout=30)
        status_agent, tasks_agent = await finish(c, agent, timeout=30)
    assert status_own == "failed"
    assert tasks_own["x"]["status"] == "failed" and tasks_own["summary"]["status"] != "completed"
    assert status_agent == "completed_with_failures"
    assert tasks_agent["sub"]["status"] == "failed" and tasks_agent["sum"]["result"] == "done"
