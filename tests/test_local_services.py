"""
Tests for gleitzeit.core.local_services (used by `gleitzeit stop` and `serve --restart`).

The stop tests only ever act on processes the test itself starts: the process finder is
replaced, so running this suite can never stop real Gleitzeit services on the machine.
"""

import os
import signal
import subprocess
import sys
import time

import psutil
import pytest

from gleitzeit.core import local_services as ls
from gleitzeit.core.local_services import LocalProcess, classify


# --------------------------------------------------------------------------- classification

@pytest.mark.parametrize("cmdline,expected", [
    # workers / supervisors / legacy orchestrator
    (["/v/bin/python", "-m", "gleitzeit.workers.runner", "--config-key", "k"], "worker"),
    (["python", "-m", "gleitzeit.workers.loki_exporter_worker", "--redis-url", "x"], "worker"),
    (["/v/bin/python", "/v/bin/gleitzeit", "serve", "--force-native"], "supervisor"),
    (["/v/bin/gleitzeit", "serve"], "supervisor"),
    (["python", "-m", "gleitzeit.cli.main", "serve"], "supervisor"),
    (["python", "-m", "gleitzeit.cli.main", "orchestrator", "start", "--config", "g.yaml"], "legacy"),
    # things the old substring match ("python" and "gleitzeit" anywhere) would have killed
    (["/v/bin/python", "-m", "pytest", "/Users/me/github/gleitzeit 0.0.7/tests"], None),
    (["/v/bin/python", "/Users/me/github/gleitzeit 0.0.7/examples/client.py"], None),
    (["vim", "gleitzeit.yaml"], None),
    (["/v/bin/python", "/v/bin/gleitzeit", "stop"], None),
    (["/v/bin/python", "/v/bin/gleitzeit", "ps"], None),
    (["python", "-m", "gleitzeit.cli.main", "status"], None),
    (["python", "-c", "print('gleitzeit serve')"], None),
    ([], None),
])
def test_classify(cmdline, expected):
    assert classify(cmdline) == expected


# --------------------------------------------------------------------------- discovery

def _fake_worker(handle_term=True):
    """A process whose argv looks like `-m gleitzeit.workers.fake` (argv after -c)."""
    code = "import time\n" + ("" if handle_term else
                              "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n") + \
           "time.sleep(60)"
    return subprocess.Popen([sys.executable, "-c", code, "-m", "gleitzeit.workers.fake"],
                            start_new_session=True)


def test_find_local_processes_finds_worker_and_excludes_self():
    proc = _fake_worker()
    try:
        time.sleep(0.3)
        found = {p.pid: p for p in ls.find_local_processes()}
        assert proc.pid in found and found[proc.pid].kind == "worker"
        assert os.getpid() not in found

        assert proc.pid not in {p.pid for p in ls.find_local_processes(exclude=[proc.pid])}
    finally:
        proc.kill()
        proc.wait()


# --------------------------------------------------------------------------- stopping

def _only(procs_by_call):
    """Replacement finder returning our test processes (still alive) on each call."""
    def finder(exclude=None):
        return [p for p in procs_by_call() if p.pid in ls._alive([p.pid])]
    return finder


def test_stop_stops_workers_with_their_process_group(monkeypatch):
    # worker that spawns a child in its own process group
    code = "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"
    worker = subprocess.Popen([sys.executable, "-c", code, "-m", "gleitzeit.workers.fake"],
                              start_new_session=True)
    time.sleep(0.5)
    child = psutil.Process(worker.pid).children()[0].pid
    lp = LocalProcess(worker.pid, "worker", [])
    monkeypatch.setattr(ls, "find_local_processes", _only(lambda: [lp]))

    report = ls.stop_local_services(timeout=5)

    worker.wait(timeout=5)
    assert report.ok
    assert [p.pid for p in report.stopped] == [worker.pid]
    assert not ls._alive([child]), "child of the worker survived"


def test_stop_kills_after_timeout(monkeypatch):
    worker = _fake_worker(handle_term=False)
    time.sleep(0.3)
    lp = LocalProcess(worker.pid, "worker", [])
    monkeypatch.setattr(ls, "find_local_processes", _only(lambda: [lp]))

    start = time.monotonic()
    report = ls.stop_local_services(timeout=1)

    worker.wait(timeout=5)
    assert report.ok
    assert [p.pid for p in report.killed] == [worker.pid]
    assert time.monotonic() - start < 5


def test_supervisors_are_stopped_before_orphans(monkeypatch):
    """A supervisor gets SIGTERM first; workers are only signalled if still alive after it exits."""
    # fake supervisor: on SIGTERM it terminates its worker, then exits (like `serve`)
    sup_code = (
        "import signal, subprocess, sys, time\n"
        "w = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', '-m', 'gleitzeit.workers.fake'],"
        " start_new_session=True)\n"
        "def stop(*_):\n"
        "    w.terminate(); w.wait(); sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        # the handler before the pid: the test signals as soon as it has read
        # the pid - printed first, a SIGTERM could arrive before the handler
        # (seen on a CI runner) and the supervisor died without its worker
        "print(w.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    sup = subprocess.Popen([sys.executable, "-c", sup_code], stdout=subprocess.PIPE, text=True)
    worker_pid = int(sup.stdout.readline())
    supervisor = LocalProcess(sup.pid, "supervisor", [])
    worker = LocalProcess(worker_pid, "worker", [])
    monkeypatch.setattr(ls, "find_local_processes", _only(lambda: [supervisor, worker]))

    signalled = []
    real_signal = ls._signal
    monkeypatch.setattr(ls, "_signal", lambda p, s: (signalled.append((p.kind, s)), real_signal(p, s)))

    report = ls.stop_local_services(timeout=5)

    sup.wait(timeout=5)
    assert report.ok
    # Only the supervisor was signalled - it stopped its own worker
    assert signalled == [("supervisor", signal.SIGTERM)]
    assert not ls._alive([worker_pid])


def test_force_uses_sigkill(monkeypatch):
    worker = _fake_worker()
    time.sleep(0.3)
    lp = LocalProcess(worker.pid, "worker", [])
    monkeypatch.setattr(ls, "find_local_processes", _only(lambda: [lp]))

    report = ls.stop_local_services(timeout=10, force=True)

    assert worker.wait(timeout=5) == -signal.SIGKILL
    assert report.ok


# --------------------------------------------------------------------------- the old registry (0.5.6)

def test_the_old_instance_registry_is_removed_once_and_nothing_else():
    import asyncio
    import redis.asyncio as aioredis
    from conftest import REDIS_URL, TEST_DB
    from gleitzeit.core.local_services import LEGACY_REMOVED_FLAG, remove_legacy_registry

    async def go():
        r = aioredis.from_url(f"{REDIS_URL}/{TEST_DB}")
        try:
            await r.delete(LEGACY_REMOVED_FLAG)
            await r.sadd("instance:registry", "gleitzei-1", "gleitzei-2")
            await r.hset("instance:gleitzei-1:info", "name", "x")
            await r.hset("machine:m1:info", "hostname", "h")
            await r.sadd("datacenter:default:machines", "m1")
            await r.sadd("service:registry:api", "gleitzei-1")             # the old per-type set
            await r.hset("service:registry:redis-monitor", "pid", "1")     # the old service registry: goes too
            await r.set("{shard:0}:instance:keep-me", "1")                 # a name that only looks alike
            first = await remove_legacy_registry(r)
            second = await remove_legacy_registry(r)
            left = sorted(k.decode() for k in await r.keys("*") if k != LEGACY_REMOVED_FLAG.encode()
                          and (b"instance" in k or b"registry" in k or b"machine" in k or b"datacenter" in k))
            await r.delete("{shard:0}:instance:keep-me", LEGACY_REMOVED_FLAG)
            return first, second, left
        finally:
            await r.aclose()
    first, second, left = asyncio.run(go())
    assert first == 6 and second == 0
    assert left == ["{shard:0}:instance:keep-me"]


# --------------------------------------------------------------------------- one registry (0.5.6)

def test_the_monitor_and_the_exporter_are_named_per_machine_and_in_the_worker_registry():
    """Both used a fixed id ("redis-monitor", "loki-exporter") - on two machines
    leader election (it compares ids) made both the leader; and they kept
    their own registry. Now: an id with the machine, the worker registry."""
    import asyncio
    import redis.asyncio as aioredis
    from conftest import REDIS_URL, TEST_DB
    from gleitzeit.core import worker_registry
    from gleitzeit.workers.loki_exporter_worker import LokiExporterWorker
    from gleitzeit.workers.redis_monitor_worker import RedisMonitorWorker

    monitor = RedisMonitorWorker(redis_url=f"{REDIS_URL}/{TEST_DB}")
    exporter = LokiExporterWorker(redis_url=f"{REDIS_URL}/{TEST_DB}")
    node = worker_registry.node_id()
    assert monitor.worker_id == f"redis_monitor-0@{node}" and exporter.worker_id == f"loki_exporter-0@{node}"

    async def go():
        r = aioredis.from_url(f"{REDIS_URL}/{TEST_DB}")
        try:
            await worker_registry.heartbeat(r, "redis_monitor", monitor.worker_id, monitor.started_at)
            listed = [w for w in await worker_registry.list_workers(r) if w["worker_id"] == monitor.worker_id]
            await worker_registry.unregister(r, "redis_monitor", monitor.worker_id)
            gone = [w for w in await worker_registry.list_workers(r) if w["worker_id"] == monitor.worker_id]
            return listed, gone
        finally:
            await r.aclose()
    listed, gone = asyncio.run(go())
    assert len(listed) == 1 and listed[0]["host"] and listed[0]["pid"] == str(os.getpid())
    assert listed[0]["started_at"] == monitor.started_at and gone == []
