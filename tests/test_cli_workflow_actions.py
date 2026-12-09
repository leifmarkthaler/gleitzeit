"""`gleitzeit workflow cancel / pause / resume` - against the running server."""

import asyncio

import pytest
from click.testing import CliRunner

from conftest import API_URL
from gleitzeit.cli.main import cli
from gleitzeit.client import GleitzeitClient
from test_e2e import finish, py

pytestmark = pytest.mark.api


async def _submit(started=False):
    """A run of two tasks; `started`: wait until it runs (a run is pausable once it has started)."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cli-actions", "tasks": [
            py("first", "import time; time.sleep(3); result = 1"),
            py("second", "result = 2", deps=["first"]),
        ]})).workflow_id
        for _ in range(120):
            if not started or getattr(await c.get_workflow_status(wf), "status", None) == "running":
                break
            await asyncio.sleep(0.25)
        return wf


async def _final(wf):
    async with GleitzeitClient(API_URL) as c:
        return (await finish(c, wf, timeout=30))[0]


def invoke(*args):
    return CliRunner().invoke(cli, ["workflow", *args, "--api-url", API_URL])


def test_pause_resume_cancel_from_the_command_line():
    wf = asyncio.run(_submit(started=True))
    paused = invoke("pause", wf, "--reason", "a look", "--by", "test")
    assert paused.exit_code == 0 and "Paused" in paused.output
    again = invoke("pause", wf)
    assert again.exit_code == 0 and "Already paused" in again.output
    resumed = invoke("resume", wf, "--by", "test")
    assert resumed.exit_code == 0 and "resumed" in resumed.output
    assert asyncio.run(_final(wf)) == "completed"

    # a finished run: cancel and resume fail, with the server's reason, exit 1
    done = invoke("cancel", wf)
    assert done.exit_code == 1 and "already finished" in done.output
    assert invoke("resume", wf).exit_code == 1


def test_cancel_several_runs():
    first, second = asyncio.run(_submit()), asyncio.run(_submit())
    result = invoke("cancel", first, second)
    assert result.exit_code == 0 and result.output.count("cancelled") == 2
    assert asyncio.run(_final(first)) == asyncio.run(_final(second)) == "cancelled"
    missing = invoke("cancel", "workflow-does-not-exist")
    assert missing.exit_code == 1 and "not found" in missing.output.lower()


def test_archive_from_the_command_line():
    """`gleitzeit workflow archive`: a finished run moves to the archive now and
    stays readable; a running one is refused; a selection by finish time."""
    first, second = asyncio.run(_submit()), asyncio.run(_submit())
    assert asyncio.run(_final(first)) == asyncio.run(_final(second)) == "completed"
    live = asyncio.run(_submit(started=True))

    result = invoke("archive", first, live)
    assert result.exit_code == 0, result.output
    assert "1 run(s) archived, 1 skipped" in result.output and "not finished (running)" in result.output

    async def read(wf):
        async with GleitzeitClient(API_URL) as c:
            return await c._request("GET", f"/workflows/{wf}")
    assert asyncio.run(read(first))["workflow_id"] == first               # from the archive now

    from datetime import datetime, timedelta
    after = (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")
    dry = invoke("archive", "--finished-after", after, "--dry-run")
    assert dry.exit_code == 0 and second in dry.output and first not in dry.output
    assert invoke("archive").exit_code == 2                              # nothing selected: a usage error
    again = invoke("archive", second)
    assert again.exit_code == 0 and "1 run(s) archived" in again.output
    assert "already archived" in invoke("archive", second).output
    assert asyncio.run(_final(live)) == "completed"
