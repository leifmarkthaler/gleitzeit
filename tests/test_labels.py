"""Labels on a run (`labels` at submit, GLEITZEIT_LABELS in the client): kept with
the run, in the run list and the report, inherited by replays. The test suite
labels its runs "test" (conftest.py) - the run list hides them by default."""

import os

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import finish, py

pytestmark = pytest.mark.api


async def entry_of(c, wf):
    runs = (await c._request("GET", "/workflows/list", params={"limit": 200}))
    runs = runs.get("workflows", runs) if isinstance(runs, dict) else runs
    return next(r for r in runs if r["workflow_id"] == wf)


async def test_labels_are_kept_listed_and_reported():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "labelled", "tasks": [py("a", "result = 1")]},
                                      labels=["nightly", "team-a"])).workflow_id
        await finish(c, wf, 30)
        entry = await entry_of(c, wf)
        report = await c.get_workflow_report(wf)
    expected = ["nightly", "team-a", "test"]          # "test": the suite's GLEITZEIT_LABELS
    assert entry["labels"] == expected and report["run"]["labels"] == expected


async def test_the_test_suite_labels_its_runs():
    assert "test" in os.environ.get("GLEITZEIT_LABELS", "").split(",")
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "plain", "tasks": [py("a", "result = 1")]})).workflow_id
        await finish(c, wf, 30)
        assert (await entry_of(c, wf))["labels"] == ["test"]


async def test_a_replay_keeps_the_labels():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "orig", "tasks": [py("a", "result = 1")]}, labels=["x"])).workflow_id
        await finish(c, wf, 30)
        new = (await c.replay_workflow(wf))["workflow_id"]
        await finish(c, new, 30)
        assert (await entry_of(c, new))["labels"] == ["x", "test"]


@pytest.mark.parametrize("labels", [["has space"], ["-leading"], ["x" * 41], [f"l{i}" for i in range(11)]])
async def test_bad_labels_are_refused(labels):
    async with GleitzeitClient(API_URL) as c:
        with pytest.raises(Exception, match="labels"):
            await c.submit_workflow({"name": "bad", "tasks": [py("a", "result = 1")]}, labels=labels)


async def test_the_task_list_leaves_out_runs_with_a_label():
    """GET /tasks/list?exclude_label=...: the runs with that label are skipped
    before paging (the UI's task list hides the test suite's runs). Every task
    carries its run's labels, when it ran and how long."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "tl", "tasks": [py("a", "result = 1")]}, labels=["tl-mark"])).workflow_id
        await finish(c, wf, 30)
        all_ = (await c._request("GET", "/tasks/list", params={"limit": 50}))["tasks"]
        without = (await c._request("GET", "/tasks/list", params=[("limit", 50), ("exclude_label", "tl-mark"),
                                                                   ("exclude_label", "nothing")]))["tasks"]
    mine = next(t for t in all_ if t["workflow_id"] == wf)
    assert mine["labels"] == ["tl-mark", "test"] and mine["name"] == "a" and mine["status"] == "completed"
    assert mine["executed_at"] and mine["finished_at"] and mine["duration_s"] is not None and mine["duration_s"] >= 0
    assert not [t for t in without if t["workflow_id"] == wf]


async def test_logs_leave_out_runs_with_a_label_and_name_their_run():
    """GET /system/logs?exclude_label=...: entries of runs with that label are left
    out on the server (the Logs page hides the test suite's runs); every entry
    names its run (workflow_name)."""
    import asyncio
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "logged-failure", "tasks": [
            py("boom", "raise ValueError('for the log')", retry={"max_attempts": 1})]}, labels=["logx"])).workflow_id
        await finish(c, wf, 30)
        mine = []
        for _ in range(40):                                  # the error entry is written by the worker
            logs = (await c._request("GET", "/system/logs", params={"level": "ERROR", "limit": 100}))["logs"]
            mine = [l for l in logs if l.get("workflow_id") == wf]
            if mine:
                break
            await asyncio.sleep(0.25)
        without = await c._request("GET", "/system/logs", params=[("level", "ERROR"), ("limit", "100"),
                                                                    ("exclude_label", "logx")])
    assert mine and mine[0]["workflow_name"] == "logged-failure"
    assert not [l for l in without["logs"] if l.get("workflow_id") == wf]
    assert "next_offset" in without and without["filters"]["exclude_label"] == ["logx"]
