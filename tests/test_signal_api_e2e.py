"""Signals sent from outside (POST /workflows/{id}/signals/{name}, gleitzeit signal send)."""

import asyncio
import os
import subprocess
import sys

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import finish, py, sig

pytestmark = pytest.mark.api


async def _waiting(c, wf, task="approve"):
    """Until the task waits for its signal - the run is "waiting" as soon as the
    task is dispatched, a moment before the task is registered for the signal
    (a signal sent then is kept, but reaches no waiting task yet)."""
    status = None
    for _ in range(240):                     # under the suite's load (8 processes) it can take a while
        tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf)}
        if (status := (tasks.get(task) or {}).get("status")) == "waiting":
            return
        await asyncio.sleep(0.25)
    raise AssertionError(f"{task} not waiting after 60 s: {status}")


def _approval(name):
    return [py("draft", "result = 'text'"),
            sig("approve", "signal/wait", ["draft"], signal_name=name, timeout=60),
            py("publish", "result = [inputs['draft'], inputs['approve']['payload']]", deps=["draft", "approve"])]


@pytest.mark.asyncio
async def test_a_person_approves_a_waiting_run():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "approval", "tasks": _approval("approve-api")})).workflow_id
        await _waiting(c, wf)
        sent = await c.send_signal(wf, "approve-api", {"approved": True, "by": "alice"}, sender="alice")
        status, tasks = await finish(c, wf, timeout=30)
    assert sent["waiting_tasks"] == 1
    assert status == "completed" and tasks["publish"]["result"] == ["text", {"approved": True, "by": "alice"}]


@pytest.mark.asyncio
async def test_a_signal_sent_early_is_kept_until_a_task_waits():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "early", "tasks": [
            py("slow", "import time; time.sleep(3); result = 1"),
            sig("approve", "signal/wait", ["slow"], signal_name="approve-early", timeout=30)]})).workflow_id
        await asyncio.sleep(1)
        sent = await c.send_signal(wf, "approve-early")
        status, _ = await finish(c, wf, timeout=30)
    assert sent["waiting_tasks"] == 0 and "kept" in sent["message"]
    assert status == "completed"


@pytest.mark.asyncio
async def test_the_cli_sends_a_signal():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cli-approval", "tasks": _approval("approve-cli")})).workflow_id
        await _waiting(c, wf)
        out = subprocess.run([sys.executable, "-m", "gleitzeit.cli.main", "signal", "send", wf, "approve-cli",
                              "--payload", '{"approved": true}', "--api-url", API_URL],
                             capture_output=True, text=True, timeout=60, env={**os.environ})
        status, tasks = await finish(c, wf, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "sent to" in out.stdout and status == "completed"
    assert tasks["publish"]["result"][1] == {"approved": True}


@pytest.mark.asyncio
async def test_refused_for_finished_or_unknown_runs_and_bad_names():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "done", "tasks": [py("a", "result = 1")]})).workflow_id
        await finish(c, wf, timeout=20)
        with pytest.raises(Exception, match="already finished"):
            await c.send_signal(wf, "x")
        with pytest.raises(Exception, match="not found"):
            await c.send_signal("workflow-does-not-exist", "x")
        with pytest.raises(Exception, match="Signal names"):
            await c.send_signal(wf, "bad name!")
