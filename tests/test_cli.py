"""CLI helpers."""

from gleitzeit.cli.main import _final_task_names_at_head


def test_final_tasks_come_from_the_graph_at_head():
    graph = {"tasks": [
        {"name": "plan", "depends_on": []},
        {"name": "dispatch", "depends_on": ["plan"]},
        {"name": "research_0", "depends_on": []},                 # added while the run ran
        {"name": "summary", "depends_on": ["research_0"]},          # added too: the final task
        {"name": "each", "depends_on": ["dispatch"]},               # a map ...
        {"name": "each[0]", "depends_on": ["dispatch"], "instance_of": "each"},   # ... its instance
    ]}
    assert _final_task_names_at_head(graph) == {"summary", "each"}


import os
import subprocess
import sys

import pytest


@pytest.mark.api
@pytest.mark.asyncio
async def test_workflow_status_and_list_show_a_run():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cli-status", "tasks": [
            {"name": "ok", "type": "python", "params": {"code": "result = 1"}},
            {"name": "bad", "type": "python", "params": {"code": "raise ValueError('nope')"}}]})).workflow_id
        await c.wait_for_workflow(wf, timeout=30)

    def cli(*args):
        out = subprocess.run([sys.executable, "-m", "gleitzeit.cli.main", "workflow", *args, "--api-url", API_URL],
                             capture_output=True, text=True, timeout=60, env={**os.environ})
        assert out.returncode == 0, out.stderr
        return out.stdout

    status = cli("status", wf)
    assert "cli-status" in status and "status:    failed" in status
    assert "- ok: completed" in status and "- bad: failed" in status and "nope" in status
    assert wf in cli("list", "--limit", "5")
