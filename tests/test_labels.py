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


async def test_the_run_list_leaves_out_runs_with_a_label():
    """GET /workflows/list?exclude_label=...: left out on the server, before
    paging - a list of the newest runs is not filled by the test suite's."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "rl-x", "tasks": [py("a", "result = 1")]}, labels=["rlx"])).workflow_id
        await finish(c, wf, 30)
        listed = await c._request("GET", "/workflows/list", params={"limit": 50})
        without = await c._request("GET", "/workflows/list", params=[("limit", "50"), ("exclude_label", "rlx")])
    assert any(w["workflow_id"] == wf for w in listed["workflows"])
    assert not any(w["workflow_id"] == wf for w in without["workflows"])
    assert all("rlx" not in (w.get("labels") or []) for w in without["workflows"])


async def test_system_overview_and_storage():
    """GET /system/overview (reachable: Redis, archive, Ollama) and
    /system/storage (Redis and the archive: counts, sizes, retention, backup) -
    no secrets in them."""
    async with GleitzeitClient(API_URL) as c:
        overview = await c._request("GET", "/system/overview")
        storage = await c._request("GET", "/system/storage")
    assert overview["redis"]["reachable"] is True and overview["version"]
    assert set(overview["archive"]) >= {"enabled", "backend"} and "configured" in overview["ollama"]
    assert storage["redis"]["keys"] > 0 and storage["redis"]["version"]
    a = storage["archive"]
    assert a["runs"]["in_redis"] >= 1 and "archived" in a["runs"] and "backup" in a
    if a.get("enabled") and a.get("reachable"):
        assert {"count", "bytes", "capped"} <= set(a["manifests"]) and {"count", "bytes"} <= set(a["objects"])
    f = storage["files"]                                       # the files of runs (core/files.py)
    assert f["backend"] and f["max_file_bytes"] > 0
    if f.get("reachable"):
        assert {"count", "bytes", "capped"} <= set(f["stored"])
    text = str(overview) + str(storage)
    assert "secret" not in text.lower() and "access_key" not in text.lower() and "password" not in text.lower()
