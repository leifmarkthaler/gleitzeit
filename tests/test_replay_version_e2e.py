"""Replay from a version of the run's history and adding a task that is
already there (docs/decisions/replay.md, section 2) - against a running
`gleitzeit serve`."""

import asyncio

import pytest

from conftest import API_URL
from gleitzeit.client import GleitzeitClient
from test_e2e import finish, py
from test_run_graph_e2e import _wait_for

pytestmark = pytest.mark.api


async def grown():
    """A run that got two tasks added while it ran: v1 `extra`, v2 `more`."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "grown", "tasks": [
            py("a", "result = 1"), py("slow", "import time; time.sleep(3); result = 2")]})).workflow_id
        await _wait_for(c, wf, "a")
        await c.add_tasks(wf, [py("extra", "result = inputs['a'] + 10", deps=["a"])], author="agent")
        await c.add_tasks(wf, [py("more", "result = inputs['extra'] * 2", deps=["extra"])], author="agent")
        assert (await finish(c, wf))[0] == "completed"
        return wf


def test_replay_from_a_version():
    async def go():
        wf = await grown()
        out = {}
        async with GleitzeitClient(API_URL) as c:
            for version in (None, 1, "head"):
                r = await c.replay_workflow(wf, version=version)
                status, tasks = await finish(c, r["workflow_id"])
                report = await c.get_workflow_report(r["workflow_id"])
                out[version] = (r, status, tasks, report)
            with pytest.raises(Exception, match="No version 7"):
                await c.replay_workflow(wf, version=7)
        return out
    out = asyncio.run(go())
    plain, one, head = out[None], out[1], out["head"]
    assert plain[0]["version"] == 0 and set(plain[2]) == {"a", "slow"}          # v0: as submitted
    assert one[0]["version"] == 1 and set(one[2]) == {"a", "slow", "extra"}
    assert one[2]["extra"]["result"] == 11 and one[3]["run"]["replay_from_version"] == 1
    assert head[0]["version"] == 2 and head[2]["more"]["result"] == 22


def test_an_added_task_on_a_map_item_refuses_the_replay():
    """It cannot be part of a definition (the replay recomputes the map) - the
    request is refused with the task named, not left out."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "on-item", "tasks": [
                py("items", "result = [1, 2]"),
                {"name": "slow", "type": "python", "depends_on": ["items"], "map": "${items}", "max_items": 5,
                 "params": {"code": "import time; time.sleep(2); result = inputs['item']",
                            "inputs": {"item": "${item}"}}}]})).workflow_id
            for _ in range(80):                                                # the map expanded
                if "slow[0]" in {t["name"] for t in await c.get_workflow_tasks(wf)}:
                    break
                await asyncio.sleep(0.25)
            await c.add_tasks(wf, [py("after_item", "result = 1", deps=["slow[0]"])])
            assert (await finish(c, wf))[0] == "completed"
            with pytest.raises(Exception, match=r"after_item.*map or loop instance|map or loop instance.*after_item"):
                await c.replay_workflow(wf, version="head")
            r = await c.replay_workflow(wf, version=0)                         # earlier: fine
            assert (await finish(c, r["workflow_id"]))[0] == "completed"
    asyncio.run(go())


def test_adding_a_task_that_is_there_already():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "idempotent", "tasks": [
                py("a", "result = 1"), py("slow", "import time; time.sleep(4); result = 2")]})).workflow_id
            await _wait_for(c, wf, "a")
            task = py("b", "result = inputs['a'] + 1", deps=["a"])
            first = await c.add_tasks(wf, [task])
            again = await c.add_tasks(wf, [task])                              # retried: nothing twice
            with pytest.raises(Exception, match="defined differently"):
                await c.add_tasks(wf, [py("b", "result = 99", deps=["a"])])
            both = await asyncio.gather(*(c.add_tasks(wf, [py("c", "result = 3")]) for _ in range(2)))
            assert (await finish(c, wf))[0] == "completed"
            history = await c.get_workflow_history(wf)
            names = [t["name"] for t in await c.get_workflow_tasks(wf)]
            return first, again, both, history, names
    first, again, both, history, names = asyncio.run(go())
    assert first["tasks"] and again["tasks"] == [] and again["already"] == ["b"]
    assert again["version"] == first["version"]                               # nothing committed
    assert sorted(len(r["tasks"]) for r in both) == [0, 1]                    # concurrent: exactly one
    assert names.count("b") == 1 and names.count("c") == 1 and len(history) == 3


def test_the_replay_command():
    from click.testing import CliRunner
    from gleitzeit.cli.main import cli
    wf = asyncio.run(grown())
    out = CliRunner().invoke(cli, ["workflow", "replay", wf, "--version", "head", "--wait", "--api-url", API_URL])
    assert out.exit_code == 0, out.output
    assert "from version 2" in out.output and "scheduled to run" in out.output and "may run" in out.output
    assert "finished: completed" in out.output
    bad = CliRunner().invoke(cli, ["workflow", "replay", wf, "--version", "x", "--api-url", API_URL])
    assert bad.exit_code == 2 and "a number, or head" in bad.output
