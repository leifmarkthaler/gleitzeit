"""A task's process dies with its worker (handlers/task_guard.py) - found
2026-12-09: a Python task's process had run on for four days after its
worker was killed, and with at-least-once delivery the task ran again
elsewhere at the same time. The guard waits on a pipe (the worker's
lifeline), not on a timer."""

import asyncio
import os
import signal
import subprocess
import sys
import textwrap

import psutil
import pytest

from gleitzeit.handlers import task_guard


def _dead(pid: int, timeout: float = 5.0) -> bool:
    try:
        psutil.Process(pid).wait(timeout)          # returns as soon as it is gone
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    return True


TASK = textwrap.dedent("""
    import os, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    print(os.getpid(), child.pid, flush=True)
    time.sleep(60)
""")


def _worker_running_a_task(then=None):
    """A stand-in worker: starts a task under the guard as the handlers do
    (own session, the lifeline's read end to the guard, the write end kept);
    the task starts a child of its own. Returns (worker, guard, task, child)."""
    code = textwrap.dedent(f"""
        import os, subprocess, sys, time
        from gleitzeit.handlers import task_guard
        r, w = os.pipe()
        p = subprocess.Popen(task_guard.guarded([sys.executable, "-c", {TASK!r}], r, {then!r}),
                             pass_fds=(r,), start_new_session=True)
        os.close(r)
        print(p.pid, flush=True)
        time.sleep(60)
    """)
    worker = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    guard = int(worker.stdout.readline())
    task, child = map(int, worker.stdout.readline().split())      # the task's own stdout, passed through
    return worker, guard, task, child


def test_the_task_and_its_children_die_when_the_worker_is_killed():
    worker, guard, task, child = _worker_running_a_task()
    assert psutil.pid_exists(task) and psutil.pid_exists(child)
    worker.send_signal(signal.SIGKILL)                              # no code of the worker runs
    worker.wait()
    assert _dead(guard) and _dead(task) and _dead(child)


def test_the_orphan_command_runs_first(tmp_path):
    """For container mode: `docker kill <name>` - here a marker file."""
    marker = tmp_path / "killed"
    worker, guard, task, child = _worker_running_a_task(
        [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"])
    worker.send_signal(signal.SIGKILL)
    worker.wait()
    assert _dead(task) and _dead(guard) and marker.exists()


def test_a_process_that_watches_itself_dies_with_the_worker_too():
    """python_runner: no guard in front of it - it watches the lifeline itself
    (task_guard.watch, a thread), started with `watches_itself`."""
    task = "from gleitzeit.handlers import task_guard\ntask_guard.watch()\n" + TASK
    code = textwrap.dedent(f"""
        import asyncio, sys, time
        from gleitzeit.handlers import task_guard
        async def main():
            p = await task_guard.start([sys.executable, "-c", {task!r}], watches_itself=True)
            print(p.pid, flush=True)
            await asyncio.sleep(60)
        asyncio.run(main())
    """)
    worker = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    runner = int(worker.stdout.readline())
    task_pid, child = map(int, worker.stdout.readline().split())
    assert task_pid == runner                                         # no guard process in between
    worker.send_signal(signal.SIGKILL)
    worker.wait()
    assert _dead(runner) and _dead(child)


def test_a_timeout_still_kills_the_whole_group():
    """The handlers kill the guard's group on a timeout: the task goes too."""
    worker, guard, task, child = _worker_running_a_task()
    os.killpg(guard, signal.SIGKILL)
    assert _dead(task) and _dead(child)
    worker.kill()
    worker.wait()


def test_transparent_otherwise(tmp_path):
    async def run(argv, data=None):
        p = await task_guard.start(argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                   stderr=asyncio.subprocess.PIPE)
        out, err = await p.communicate(data)
        return p.returncode, out, err.decode()

    async def go():
        return (await run([sys.executable, "-c", "import sys; print(sys.stdin.read().upper()); sys.exit(3)"], b"hi"),
                await run([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]),
                await run([str(tmp_path / "no-such-command")]),
                await run([sys.executable, "-c", "import os; print(sorted(os.listdir('/dev/fd')))"]))
    upper, killed, missing, fds = asyncio.run(go())
    assert upper[:2] == (3, b"HI\n")
    assert killed[0] == -signal.SIGTERM                                  # dies by the same signal
    assert missing[0] == 127 and "No such file" in task_guard.cannot_start(missing[2])
    assert task_guard.cannot_start("an ordinary error") is None
    assert fds[1].decode().strip() in ("['0', '1', '2']", "['0', '1', '2', '3']")   # no lifeline in the task


@pytest.mark.asyncio
async def test_the_handlers_start_their_tasks_under_the_guard(monkeypatch):
    from gleitzeit.core.models import Task
    from gleitzeit.handlers.shell import ShellHandler
    seen = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kwargs):
        seen.append(argv)
        return await real(*argv, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    handler = ShellHandler({"allowed_commands": ["echo"]})
    task = Task(id="t", workflow_id="w", name="t", protocol="shell/v1", method="shell/exec",
                params={"command": "echo", "args": ["ok"]})
    result = await handler.execute(task)
    assert seen and seen[0][:4] == (sys.executable, "-I", "-S", "-c") and "--" in seen[0]
    assert "ok" in str(result.result)


@pytest.mark.asyncio
async def test_python_tasks_run_the_runner_directly_with_the_lifeline(monkeypatch):
    from gleitzeit.core.models import Task
    from gleitzeit.handlers.python import PythonHandler
    seen = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kwargs):
        seen.append((argv, kwargs))
        return await real(*argv, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    handler = PythonHandler({})
    task = Task(id="t", workflow_id="w", name="t", protocol="python/v1", method="python/execute",
                params={"code": "result = 6 * 7"})
    result = await handler.execute(task)
    argv, kwargs = seen[0]
    assert "gleitzeit.handlers.python_runner" in argv and "-S" not in argv      # no guard in front
    assert task_guard.LIFELINE_ENV in kwargs["env"] and kwargs["pass_fds"]
    assert result.result == 42


# --------------------------------------------------------------------------- audit 0.5.6, S3

def test_the_result_file_is_read_only_as_a_regular_file_of_bounded_size(tmp_path, monkeypatch):
    """What the task (in container mode: the container) leaves in /work: a link
    to /dev/zero filled the worker's memory, a FIFO blocked it, a link to a
    host file read that file."""
    import os
    import time
    import pytest
    from gleitzeit.core import blobs
    from gleitzeit.handlers.python import _read_result
    good = tmp_path / "result.json"
    good.write_text('{"success": true}')
    assert _read_result(good) == '{"success": true}'
    link = tmp_path / "link.json"
    link.symlink_to("/dev/zero")
    with pytest.raises(ValueError):
        _read_result(link)
    host = tmp_path / "host.json"
    host.symlink_to(good)                                   # a link to a file: not followed either
    with pytest.raises(ValueError):
        _read_result(host)
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    began = time.monotonic()
    with pytest.raises(ValueError):
        _read_result(fifo)
    assert time.monotonic() - began < 2                     # not waited on
    monkeypatch.setattr(blobs, "MAX_VALUE", 10)
    big = tmp_path / "big.json"
    big.write_text('"' + "x" * 20 + '"')
    with pytest.raises(ValueError, match="larger than"):
        _read_result(big)


async def test_output_is_held_only_up_to_its_limit():
    import asyncio
    import sys
    from gleitzeit.handlers.task_guard import communicate_capped
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import sys; sys.stdout.write('a' * 5_000_000 + 'END'); "
                              "sys.stderr.write(sys.stdin.read())",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await communicate_capped(process, b"from stdin", 1000)
    assert len(out) == 1000 and out.endswith(b"END") and err == b"from stdin" and process.returncode == 0


# --------------------------------------------------------------------------- audit 0.5.6, E7

async def test_what_a_task_leaves_running_ends_with_it(tmp_path):
    """A background process of a task (`nohup x &`, a Popen not waited for) ran
    on unwatched once the task completed; one that kept stdout open held the
    task until its timeout."""
    import time
    from gleitzeit.core.models import Task, TaskStatus
    from gleitzeit.handlers.shell import ShellHandler
    from gleitzeit.handlers.python import PythonHandler
    pidfile = tmp_path / "pid"

    def shell(script, timeout=20):
        return Task(id="t", name="t", workflow_id="w", protocol="shell/v1", method="shell/exec",
                    params={"command": "sh", "args": ["-c", script]}, timeout=timeout)

    # detached from the output: the task completes, its background process ends
    r = await ShellHandler({}).execute(shell(f"nohup sleep 60 >/dev/null 2>&1 & echo $! > {pidfile}; echo done"))
    assert r.status == TaskStatus.COMPLETED and r.result["stdout"] == "done"
    assert _dead(int(pidfile.read_text()))

    # holding stdout: the task completes at once instead of at its timeout
    started = time.monotonic()
    r = await ShellHandler({}).execute(shell(f"sleep 60 & echo $! > {pidfile}; echo done"))
    assert r.status == TaskStatus.COMPLETED and time.monotonic() - started < 10
    assert _dead(int(pidfile.read_text()))

    code = (f"import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(pidfile)!r}, 'w').write(str(p.pid)); result = 1")
    r = await PythonHandler({}).execute(Task(id="p", name="p", workflow_id="w", protocol="python/v1",
                                             method="python/execute", params={"code": code}))
    assert r.status == TaskStatus.COMPLETED and _dead(int(pidfile.read_text()))


async def test_a_process_that_left_the_group_cannot_hold_the_task(tmp_path):
    """E10 (adversarial audit): a child that left the process group (setsid)
    and kept stdout open made a timeout or cancel wait for it forever -
    process.wait() returns only once the pipes are closed. Bounded now; that
    child itself is not ended (it is outside the group - documented)."""
    import time
    from gleitzeit.core.models import Task, TaskStatus
    from gleitzeit.handlers.shell import ShellHandler
    pidfile = tmp_path / "pid"
    escape = (f"python3 -c \"import os, time; open('{pidfile}', 'w').write(str(os.getpid())); "
              f"os.setsid(); time.sleep(60)\" &")
    try:
        for script, timeout, status in ((escape + " sleep 60", 2, TaskStatus.FAILED),      # timeout
                                        (escape + " echo done", 30, TaskStatus.COMPLETED)):  # completes
            started = time.monotonic()
            task = Task(id="t", name="t", workflow_id="w", protocol="shell/v1", method="shell/exec",
                        params={"command": "sh", "args": ["-c", script]}, timeout=timeout)
            r = await asyncio.wait_for(ShellHandler({}).execute(task), 20)
            assert r.status == status and time.monotonic() - started < timeout + 5
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
