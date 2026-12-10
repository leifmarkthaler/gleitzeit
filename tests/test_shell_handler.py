"""Shell handler: programs run without a shell, with a minimal environment."""

import sys

import pytest

from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.shell import ShellHandler

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX programs")


async def run(params, config=None, timeout=None):
    task = Task(id="t1", name="t1", workflow_id="w1", protocol="shell/v1", method="shell/exec",
                params=params, **({"timeout": timeout} if timeout else {}))
    return await ShellHandler(config or {}).execute(task)


async def test_stdout_and_exit_code():
    r = await run({"command": "echo", "args": ["hello", "world"]})
    assert r.status == TaskStatus.COMPLETED
    assert r.result == {"stdout": "hello world", "stderr": "", "exit_code": 0}


async def test_arguments_are_not_interpreted_by_a_shell():
    r = await run({"command": "echo", "args": ["a; echo injected", "$(whoami)", "`id`"]})
    assert r.result["stdout"] == "a; echo injected $(whoami) `id`"


async def test_stdin():
    r = await run({"command": "wc", "args": ["-w"], "stdin": "one two three"})
    assert r.result["stdout"].strip() == "3"


async def test_non_zero_exit_fails_with_stderr():
    r = await run({"command": "sh", "args": ["-c", "echo broken >&2; exit 3"]})
    assert r.status == TaskStatus.FAILED
    assert r.error.startswith("[TASK_EXECUTION_FAILED] sh exited with code 3: broken")


async def test_ok_exit_codes():
    r = await run({"command": "sh", "args": ["-c", "exit 1"], "ok_exit_codes": [0, 1]})
    assert r.status == TaskStatus.COMPLETED and r.result["exit_code"] == 1


async def test_parse_json():
    r = await run({"command": "echo", "args": ['{"a": [1, 2]}'], "parse": "json"})
    assert r.result["json"] == {"a": [1, 2]}


async def test_unknown_program_is_a_configuration_error():
    r = await run({"command": "no-such-program-gleitzeit"})
    assert r.status == TaskStatus.FAILED and r.error.startswith("[CONFIGURATION_ERROR] Command not found")


async def test_allowed_commands():
    r = await run({"command": "echo", "args": ["x"]}, {"allowed_commands": ["claude"]})
    assert r.status == TaskStatus.FAILED and "[FORBIDDEN]" in r.error
    r = await run({"command": "echo", "args": ["x"]}, {"allowed_commands": ["echo"]})
    assert r.status == TaskStatus.COMPLETED


async def test_minimal_environment(monkeypatch):
    monkeypatch.setenv("GLEITZEIT_SECRET_FOR_TEST", "leak")
    r = await run({"command": "env", "env": {"MY_VAR": "1"}})
    assert "GLEITZEIT_SECRET_FOR_TEST" not in r.result["stdout"]
    assert "MY_VAR=1" in r.result["stdout"]


async def test_timeout_kills_the_process():
    r = await run({"command": "sleep", "args": ["10"]}, timeout=1)
    assert r.status == TaskStatus.FAILED and r.error.startswith("[TASK_TIMEOUT]")


async def test_allowed_commands_are_compared_as_the_programs_that_would_run(tmp_path):
    """Audit 0.5.6, S4: by name only, `/tmp/x/echo` passed for an allowed
    `echo`, and a task's own PATH chose which `echo` ran."""
    import os
    fake = tmp_path / "echo"
    fake.write_text("#!/bin/sh\necho forged\n")
    fake.chmod(0o755)
    allowed = {"allowed_commands": ["echo"]}
    r = await run({"command": str(fake), "args": ["x"]}, allowed)                 # same name, other program
    assert r.status == TaskStatus.FAILED and "[FORBIDDEN]" in r.error
    r = await run({"command": "echo", "args": ["x"], "env": {"PATH": str(tmp_path)}}, allowed)   # PATH from the task
    assert r.status == TaskStatus.COMPLETED and r.result["stdout"].strip() == "x"
    real = os.path.realpath(__import__("shutil").which("echo"))
    r = await run({"command": real, "args": ["y"]}, allowed)                       # the allowed one, by its path
    assert r.status == TaskStatus.COMPLETED


async def test_loader_variables_from_a_task_are_dropped():
    r = await run({"command": "env", "env": {"LD_PRELOAD": "/tmp/x.so", "DYLD_INSERT_LIBRARIES": "/tmp/x.dylib",
                                             "MY_VAR": "1"}})
    assert "LD_PRELOAD" not in r.result["stdout"] and "DYLD_INSERT" not in r.result["stdout"]
    assert "MY_VAR=1" in r.result["stdout"]
