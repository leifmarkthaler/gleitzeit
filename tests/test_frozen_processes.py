"""A process stopped by a signal (SIGSTOP, a suspended job) is frozen, not
running (found 2026-12-11: a benchmark's workers sat stopped for over an hour
while every status said "running"). Gleitzeit reports it - it does not resume
or restart it: whoever stopped it meant it.

- a frozen worker: `ps`, `worker list` and GET /workers show it as frozen, also
  after its registry entry expired (core/worker_registry.frozen_workers); serve
  logs it and does not restart it;
- a frozen task process: its worker's heartbeat names it;
- a frozen worker resumed after its tasks were handed on stops them instead of
  running them to the end next to their retry (_stop_reason: given_away).
"""

import os
import signal
import socket
import subprocess
import sys
import time

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import worker_registry as wr
from gleitzeit.core.async_process_manager import AsyncProcessManager
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker

pytestmark = pytest.mark.redis
WORKER = "task_execution-7@frozen-test"


def stopped(pid, timeout=5.0):
    import psutil
    end = time.time() + timeout
    while time.time() < end:
        if psutil.Process(pid).status() == psutil.STATUS_STOPPED:
            return True
        time.sleep(0.02)
    return False


def _seen(pid):
    """What psutil reports of a process - for an assertion's message."""
    try:
        import psutil
        p = psutil.Process(pid)
        return {"pid": pid, "status": p.status(), "cmdline": p.cmdline()}
    except Exception as e:
        return {"pid": pid, "error": repr(e)}


@pytest.fixture
def process():
    """A long-running process whose command line names gleitzeit (what a worker's does)."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # gleitzeit.workers test"])
    yield proc
    os.kill(proc.pid, signal.SIGCONT)
    proc.kill()
    proc.wait()


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


async def register(r, pid):
    await wr.register(r, "task_execution", WORKER, {
        "worker_type": "task_execution", "worker_id": WORKER, "status": "running",
        "host": socket.gethostname(), "pid": pid})


async def test_a_stopped_worker_is_frozen_also_after_its_entry_expired(r, process):
    await register(r, process.pid)
    assert await wr.frozen_workers(r) == []                       # running: not frozen

    os.kill(process.pid, signal.SIGSTOP)
    assert stopped(process.pid)
    [entry] = await wr.frozen_workers(r)
    assert entry["worker_id"] == WORKER and entry["state"] == "frozen" and entry["registered"] == "yes"

    # its heartbeat stopped: the registry entry expires - it used to vanish
    await r.delete(wr.registry_key("task_execution", WORKER).encode())
    assert await wr.list_workers(r) == []
    [entry] = await wr.frozen_workers(r)
    assert entry["worker_id"] == WORKER and entry["registered"] == "no" and entry["pid"] == str(process.pid)

    os.kill(process.pid, signal.SIGCONT)
    assert await wr.frozen_workers(r) == []                       # resumed


async def test_a_worker_stopped_on_purpose_is_not_reported(r, process):
    await register(r, process.pid)
    os.kill(process.pid, signal.SIGSTOP)
    assert stopped(process.pid)
    await wr.unregister(r, "task_execution", WORKER)              # its clean shutdown
    assert await wr.frozen_workers(r) == []


async def test_an_entry_of_another_machine_or_a_reused_pid_is_not_judged(r, process):
    await wr.register(r, "task_execution", WORKER, {
        "worker_type": "task_execution", "worker_id": WORKER, "host": "elsewhere", "pid": process.pid})
    os.kill(process.pid, signal.SIGSTOP)
    assert stopped(process.pid), _seen(process.pid)
    frozen = await wr.frozen_workers(r)
    # another host: cannot be told. Seen failing once in four full runs (independent
    # review), not reproduced in 150 runs alone and 30 under parallel load; the
    # entries it judged are in the message - a foreign entry in this test
    # database, or a host name that changed between two calls, would show there
    assert frozen == [], (frozen, socket.gethostname(), await r.zrange(wr.SEEN_INDEX, 0, -1))
    other = subprocess.Popen(["sleep", "60"])                     # no gleitzeit in its command line
    try:
        os.kill(other.pid, signal.SIGSTOP)
        assert stopped(other.pid), _seen(other.pid)
        host = socket.gethostname()
        state = wr.process_state({"host": host, "pid": str(other.pid)})
        assert state == "gone", (state, host, socket.gethostname(), _seen(other.pid))
    finally:
        os.kill(other.pid, signal.SIGCONT)
        other.kill()
        other.wait()


def test_a_stopped_task_process_is_named(process):
    assert process.pid not in wr.stopped_children()
    os.kill(process.pid, signal.SIGSTOP)
    assert stopped(process.pid)
    assert process.pid in wr.stopped_children()


def test_serve_sees_a_frozen_worker_and_does_not_count_it_running(process):
    assert not AsyncProcessManager._stopped(process.pid)
    os.kill(process.pid, signal.SIGSTOP)
    assert stopped(process.pid)
    assert AsyncProcessManager._stopped(process.pid)


async def test_an_attempt_handed_on_is_given_away(r):
    """What a resumed worker's cancel poll decides (task_execution_worker._stop_reason)."""
    wf, task = "workflow-frozen-1", "task-1"
    key = sh.get_task_key(task, wf).encode()
    worker = TaskExecutionWorker.__new__(TaskExecutionWorker)
    worker.redis = r

    await r.hset(key, mapping={b"status": b"running", b"execution_id": b"mine"})
    assert await worker._stop_reason(task, wf, "mine") is None
    await r.hset(key, b"lost_execution_id", b"mine")              # the reconciliation declared it lost
    assert await worker._stop_reason(task, wf, "mine") == "given_away"
    await r.hset(key, mapping={b"execution_id": b"retry", b"lost_execution_id": b""})
    assert await worker._stop_reason(task, wf, "mine") == "given_away"   # the retry started elsewhere
    assert await worker._stop_reason(task, wf, "retry") is None
    await r.hset(key, b"status", b"cancelled")
    assert await worker._stop_reason(task, wf, "retry") == "cancelled"
    assert await worker._was_cancelled(task, wf)
