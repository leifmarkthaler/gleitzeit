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
    # among the newest failed runs - with tests running in parallel (pytest -n),
    # other runs are newer than this one: the 5 newest of all were not enough
    assert wf in cli("list", "--status", "failed", "--limit", "200")


def test_docker_logs_use_the_compose_project(monkeypatch):
    """`gleitzeit logs` in Docker mode: the compose project "gleitzeit" (it looked
    for a docker-compose-proper.yml that does not exist and showed nothing)."""
    from click.testing import CliRunner
    from gleitzeit.cli import logs_command, mode_utils

    calls = []

    class Done:
        returncode, stdout = 0, "abc123\n"

    def run(cmd, **kwargs):
        calls.append(cmd)
        return Done()

    monkeypatch.setattr(mode_utils.subprocess, "run", run)
    monkeypatch.setattr(logs_command.subprocess, "run", run)
    result = CliRunner().invoke(logs_command.logs, ["gleitzeit", "-n", "20", "--since", "10m"])

    assert result.exit_code == 0, result.output
    assert calls[0] == ["docker", "compose", "-p", "gleitzeit", "ps", "-q"]          # detection
    assert calls[1] == ["docker", "compose", "-p", "gleitzeit", "logs", "--tail", "20", "--since", "10m",
                        "gleitzeit"]


def test_removed_commands_are_gone():
    """scale (no worker containers to scale: one container runs serve), the
    unsharded admin commands and clean's Docker options are removed."""
    from click.testing import CliRunner
    from gleitzeit.cli.main import cli

    runner = CliRunner()
    for args in (["scale", "task_execution=2"], ["admin", "metrics"], ["admin", "clear-streams"],
                 ["clean", "--volumes"], ["clean", "--images"]):
        assert runner.invoke(cli, args).exit_code == 2, args          # usage error: no such command/option


@pytest.mark.api
@pytest.mark.asyncio
async def test_the_error_of_an_invalid_definition_is_shown(tmp_path):
    """A run whose definition the loader rejected: failed, 0 tasks - and the
    reason was printed nowhere (submit --wait, workflow status)."""
    from conftest import API_URL
    path = tmp_path / "bad.yaml"
    path.write_text("name: cli-invalid\ntasks:\n  - name: a\n    type: python\n"
                    "    params: {code: 'result = 1'}\n    depends_on: [missing]\n")

    def cli(*args):
        out = subprocess.run([sys.executable, "-m", "gleitzeit.cli.main", *args, "--api-url", API_URL],
                             capture_output=True, text=True, timeout=60, env={**os.environ})
        assert out.returncode == 0, out.stderr
        return out.stdout

    submitted = cli("submit", "--wait", "--timeout", "30", str(path))
    assert "status: failed" in submitted and "unknown dependency: missing" in submitted
    wf = submitted.split(" -> ")[1].split()[0]
    status = cli("workflow", "status", wf)
    assert "status:    failed" in status and "unknown dependency: missing" in status
