"""The process manager (core/async_process_manager.py): restart keeps a
process's environment and directory; signalling the process group of a
process that has already exited never hits another process that now has its
PID."""

import asyncio
import os
import signal
import subprocess
import sys

import pytest

from gleitzeit.core.async_process_manager import AsyncProcessManager, ProcessInfo

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")


async def test_restart_keeps_env_and_cwd(tmp_path):
    """restart_process started the command again without the env and cwd it was
    started with."""
    out = tmp_path / "out.txt"
    code = ("import os, time; open(os.environ['OUT'], 'a').write(os.environ.get('MARK', '-') + ' ' + os.getcwd() + '\\n'); "
            "time.sleep(30)")
    manager = AsyncProcessManager()
    try:
        await manager.start_process("probe", [sys.executable, "-c", code],
                                    env={"MARK": "kept", "OUT": str(out)}, cwd=tmp_path)
        assert await manager.restart_process("probe")
        await asyncio.sleep(0.5)
    finally:
        await manager.stop_all(timeout=5)
    lines = out.read_text().splitlines()
    assert lines == [f"kept {os.path.realpath(tmp_path)}"] * 2 or lines == [f"kept {tmp_path}"] * 2, lines


async def test_stopping_an_exited_process_spares_whoever_has_its_pid_now():
    """A process that exited keeps its entry until the monitor sees it. Stopping it
    sent SIGKILL to the process group of its old PID - which by then may lead
    another process group (PIDs are reused; every worker leads its own group).
    Simulated: the entry's PID is that of a live, unrelated group leader."""
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        finished = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
        await finished.wait()                                   # exited and reaped
        manager = AsyncProcessManager()
        manager.processes["old"] = ProcessInfo(pid=other.pid, name="old", command=["x"], process=finished)
        assert await manager.stop_process("old")
        await asyncio.sleep(0.2)
        assert other.poll() is None, "the unrelated process group was killed"
        manager.processes["old"] = ProcessInfo(pid=other.pid, name="old", command=["x"], process=finished)
        manager.kill_all_now()
        await asyncio.sleep(0.2)
        assert other.poll() is None, "kill_all_now killed the unrelated process group"
    finally:
        other.kill()
        other.wait()


async def test_leftovers_of_an_exited_process_are_still_stopped():
    """The group is still signalled when its PID is free: what is left in it are
    the process's own children (e.g. a pool executor)."""
    code = ("import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)")
    manager = AsyncProcessManager()
    info = await manager.start_process("parent", [sys.executable, "-c", code])
    await asyncio.sleep(0.5)
    pgid = info.pid
    os.kill(info.pid, signal.SIGKILL)                          # only the leader dies
    await info.process.wait()
    assert await manager.stop_process("parent")
    await asyncio.sleep(0.3)
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)                                     # nothing left in the group
