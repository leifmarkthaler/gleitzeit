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
