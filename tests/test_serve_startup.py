"""
Tests for native `gleitzeit serve` startup/shutdown (AsyncProcessManager / AsyncServiceManager).

Covers the 0.0.8 startup fixes:
- stopping a service also stops its grandchildren (process-group signalling)
- stop escalates to SIGKILL when a child ignores SIGTERM
- `count:` starts N uniquely named instances (api/ui stay at 1)
- CLI overrides are applied without mutating the YAML config, and the UI learns the API host
- crashed workers are restarted with their effective config, at most N times per window
- stop_all unregisters the services it started
- detection of already-running local workers (needs Redis)
"""

import asyncio
import os
import socket
import sys

import psutil
import pytest

from conftest import TEST_REDIS_URL
from gleitzeit.core.async_process_manager import (
    AsyncProcessManager,
    AsyncServiceManager,
    _classify_log_line,
)


def _service_manager(workers=None) -> AsyncServiceManager:
    """An AsyncServiceManager without touching config files or Redis."""
    mgr = AsyncServiceManager.__new__(AsyncServiceManager)
    mgr.config = {'workers': workers or []}
    mgr.redis_url = TEST_REDIS_URL
    mgr.process_manager = AsyncProcessManager(file_logging_enabled=False)
    mgr.handler_configs = {}
    mgr.redis_client = None
    mgr.smart_manager = None
    mgr.existing_services = {}
    mgr.worker_specs = {}
    return mgr


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _wait_for_children(pid: int, n: int, timeout: float = 5.0):
    proc = psutil.Process(pid)
    for _ in range(int(timeout / 0.1)):
        kids = proc.children(recursive=True)
        if len(kids) >= n:
            return kids
        await asyncio.sleep(0.1)
    raise AssertionError(f"process {pid} did not spawn {n} children")


# --------------------------------------------------------------------------- process groups

@pytest.mark.asyncio
async def test_stop_process_also_stops_grandchildren():
    pm = AsyncProcessManager(file_logging_enabled=False)
    script = "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"
    info = await pm.start_process("parent", [sys.executable, "-c", script])
    grandchild = (await _wait_for_children(info.pid, 1))[0].pid

    assert await pm.stop_process("parent", timeout=5)

    await asyncio.sleep(0.3)
    assert not _alive(info.pid)
    assert not _alive(grandchild), "grandchild survived - process group was not signalled"


@pytest.mark.asyncio
async def test_stop_process_escalates_to_sigkill():
    pm = AsyncProcessManager(file_logging_enabled=False)
    script = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    info = await pm.start_process("stubborn", [sys.executable, "-c", script])

    await pm.stop_process("stubborn", timeout=1)

    assert not _alive(info.pid)
    assert "stubborn" not in pm.processes


# --------------------------------------------------------------------------- worker counts

@pytest.mark.asyncio
async def test_count_starts_uniquely_named_instances():
    mgr = _service_manager(workers=[
        {'worker_type': 'timer', 'count': 2},
        {'worker_type': 'api', 'count': 3},   # api binds a port -> forced to 1
        {'worker_type': 'dependency'},        # no count -> 1
    ])
    calls = []

    async def fake_start_worker(config, index=0):
        calls.append((config['worker_type'], index))

    mgr.start_worker = fake_start_worker
    started, failed = await mgr.start_essential_workers({})

    assert calls == [('timer', 0), ('timer', 1), ('api', 0), ('dependency', 0)]
    assert started == ['timer-0', 'timer-1', 'api-0', 'dependency-0']
    assert failed == []


@pytest.mark.asyncio
async def test_failed_worker_is_reported_and_others_still_start():
    mgr = _service_manager(workers=[{'worker_type': 'a'}, {'worker_type': 'b'}])

    async def fake_start_worker(config, index=0):
        if config['worker_type'] == 'a':
            raise RuntimeError("boom")

    mgr.start_worker = fake_start_worker
    started, failed = await mgr.start_essential_workers({})

    assert started == ['b-0']
    assert failed == ['a-0']


# --------------------------------------------------------------------------- CLI overrides

def test_overrides_reach_ui_and_do_not_mutate_yaml_config():
    mgr = _service_manager()
    yaml_ui = {'worker_type': 'ui', 'extra': {'host': '0.0.0.0', 'port': 8004}}
    overrides = {'ui_host': '127.0.0.1', 'ui_port': 9004, 'api_host': '127.0.0.1', 'api_port': 9000}

    effective = mgr._apply_overrides(yaml_ui, overrides)

    assert effective['extra'] == {'host': '127.0.0.1', 'port': 9004,
                                  'api_port': 9000, 'api_host': '127.0.0.1'}
    assert yaml_ui['extra'] == {'host': '0.0.0.0', 'port': 8004}, "YAML config was mutated"


def test_mode_flags_filter_workers():
    mgr = _service_manager()
    assert mgr._apply_overrides({'worker_type': 'timer'}, {'api_only': True}) is None
    assert mgr._apply_overrides({'worker_type': 'api'}, {'workers_only': True}) is None
    assert mgr._apply_overrides({'worker_type': 'ui'}, {'no_ui': True}) is None
    assert mgr._apply_overrides({'worker_type': 'api'}, {'api_only': True}) is not None


def test_ports_come_from_options_then_config_and_the_offset_is_added_once():
    from gleitzeit.cli.serve_unified import resolve_endpoints
    config = {'workers': [{'worker_type': 'api', 'extra': {'host': '127.0.0.1', 'port': 9000}},
                          {'worker_type': 'ui', 'extra': {'port': 9004}},
                          {'worker_type': 'timer'}]}

    # the config file's ports (serve used 8000 / 8004 whatever the file said)
    assert resolve_endpoints(config) == {'api_host': '127.0.0.1', 'api_port': 9000,
                                         'ui_host': '0.0.0.0', 'ui_port': 9004}
    # options win; --port-offset once (it was added twice: printed URLs were wrong)
    assert resolve_endpoints(config, api_port=7000, port_offset=10) == {
        'api_host': '127.0.0.1', 'api_port': 7010, 'ui_host': '0.0.0.0', 'ui_port': 9014}
    assert resolve_endpoints({}, port_offset=1) == {'api_host': '0.0.0.0', 'api_port': 8001,
                                                    'ui_host': '0.0.0.0', 'ui_port': 8005}


@pytest.mark.asyncio
async def test_start_all_uses_the_ports_it_is_given(monkeypatch):
    """serve passes the effective ports (offset applied); start_all must not add it again."""
    import gleitzeit.core.async_process_manager as apm
    mgr = _service_manager()
    mgr.config_manager = type('CM', (), {'get_value': lambda self, key: {}})()
    seen = {}

    async def check_redis_and_running_workers():
        mgr.existing_services = {}

    async def start_essential_workers(overrides):
        seen.update(overrides)
        return [], []

    async def validate(_redis):
        return None

    monkeypatch.setattr(mgr, '_check_redis_and_running_workers', check_redis_and_running_workers)
    monkeypatch.setattr(mgr, 'start_essential_workers', start_essential_workers)
    monkeypatch.setattr(apm, 'validate_sharding_config', validate)
    mgr.port_offset = 10        # what serve's --port-offset 10 used to leave here

    await mgr.start_all(api_port=8010, ui_port=8014)

    assert seen['api_port'] == 8010 and seen['ui_port'] == 8014


# --------------------------------------------------------------------------- restarts

class _DeadProcesses:
    """Stand-in process manager that reports the given process names as dead every poll."""

    def __init__(self, names):
        self.names = names
        self.processes = {}

    async def monitor_processes(self):
        return {n: {'status': 'dead', 'exit_code': 1} for n in self.names}


@pytest.mark.asyncio
async def test_monitor_restarts_with_effective_config_then_backs_off(monkeypatch):
    mgr = _service_manager()
    effective = {'worker_type': 'api', 'extra': {'host': '127.0.0.1', 'port': 9000}}
    mgr.worker_specs = {'worker_api-0': (effective, 0)}
    mgr.process_manager = _DeadProcesses(['worker_api-0'])
    restarts = []

    async def fake_start_worker(config, index=0):
        restarts.append((config, index))

    mgr.start_worker = fake_start_worker

    real_sleep = asyncio.sleep
    polls = 0

    async def fast_sleep(_):
        nonlocal polls
        polls += 1
        if polls >= 6:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(asyncio, 'sleep', fast_sleep)
    with pytest.raises(asyncio.CancelledError):
        await mgr.monitor_loop(max_restarts=3, window_seconds=300)

    # Died on all 6 polls, restarted at once 3 times - with the CLI-overridden
    # config; the 4th waits (backoff), it is not given up
    assert len(restarts) == 3
    assert all(cfg is effective and idx == 0 for cfg, idx in restarts)


class _Watched:
    """A process list as the real one: a worker that failed to start is not in it."""
    def __init__(self):
        self.report = {}

    async def monitor_processes(self):
        report, self.report = self.report, {}
        return report


@pytest.mark.asyncio
async def test_a_worker_whose_restart_fails_is_tried_again_until_it_is_back():
    """The restart failed (Redis refused writes: the worker died at once) and
    dropped the worker from the watched processes - it was never tried again,
    lost-task detection stayed down. Now: again after 5 s, 10 s, 20 s, ..."""
    mgr = _service_manager()
    mgr.worker_specs = {'worker_reconciliation-0': ({'worker_type': 'reconciliation'}, 0)}
    mgr.process_manager = _Watched()
    tries, fail_until = [], 3

    async def start_worker(config, index=0):
        tries.append(now)
        if len(tries) <= fail_until:
            raise RuntimeError("Process worker_reconciliation-0 failed to start")
    mgr.start_worker = start_worker

    state = {"restarts": {}, "down": {}}
    mgr.process_manager.report = {'worker_reconciliation-0': {'status': 'dead', 'exit_code': 1}}
    for now in range(0, 60):                                     # one round per second
        await mgr._monitor_once(state, float(now))
    assert tries == [0, 5, 15, 35]                               # 5 s, then 10 s, then 20 s later
    assert state["down"] == {}                                   # back - nothing left to bring back


@pytest.mark.asyncio
async def test_the_wait_between_tries_stops_growing_at_five_minutes():
    mgr = _service_manager()
    mgr.worker_specs = {'worker_x-0': ({}, 0)}
    mgr.process_manager = _Watched()
    tries = []

    async def start_worker(config, index=0):
        tries.append(now)
        raise RuntimeError("still failing")
    mgr.start_worker = start_worker
    state = {"restarts": {}, "down": {}}
    mgr.process_manager.report = {'worker_x-0': {'status': 'dead', 'exit_code': 1}}
    for now in range(0, 3000):
        await mgr._monitor_once(state, float(now))
    gaps = [b - a for a, b in zip(tries, tries[1:])]
    assert gaps[:6] == [5, 10, 20, 40, 80, 160] and set(gaps[7:]) == {300}


# --------------------------------------------------------------------------- stop_all

@pytest.mark.asyncio
async def test_stop_all_stops_the_started_services():
    mgr = _service_manager()
    started = [await mgr.process_manager.start_process(n, [sys.executable, "-c", "import time; time.sleep(60)"])
               for n in ("worker_x-0", "worker_y-0")]

    await mgr.stop_all(timeout=5)

    assert mgr.process_manager.processes == {}
    assert all(p.process.returncode is not None for p in started)       # stopped, not left running


# --------------------------------------------------------------------------- log classification

@pytest.mark.parametrize("line,expected", [
    ("2026-01-01 - uvicorn.error - INFO - Started server process", 0),
    ("2026-01-01 - gleitzeit.x - INFO - task failed: retrying", 0),
    ("2026-01-01 - gleitzeit.x - WARNING - slow", 30),
    ("2026-01-01 - gleitzeit.x - ERROR - boom", 40),
    ("Traceback (most recent call last):", 40),
])
def test_log_line_classification(line, expected):
    assert _classify_log_line(line) == expected


# --------------------------------------------------------------------------- already running


@pytest.mark.asyncio
@pytest.mark.redis
async def test_find_running_local_workers():
    import redis.asyncio as aioredis
    from gleitzeit.core.worker_registry import register, unregister

    mgr = _service_manager()
    # A process whose command line looks like a worker, plus a stale entry with a dead pid
    # and one from another host. Only the first must be reported.
    fake_worker = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)", "gleitzeit.workers.runner")
    dead_pid = 2 ** 22 - 7
    host = socket.gethostname()
    entries = {
        "zz_test-live": {"worker_id": "zz_test-live", "host": host, "pid": fake_worker.pid},
        "zz_test-dead": {"worker_id": "zz_test-dead", "host": host, "pid": dead_pid},
        "zz_test-remote": {"worker_id": "zz_test-remote", "host": "elsewhere", "pid": os.getpid()},
        "zz_test-notworker": {"worker_id": "zz_test-notworker", "host": host, "pid": os.getpid()},
    }
    client = aioredis.from_url(mgr.redis_url)
    try:
        for worker_id, info in entries.items():
            await register(client, "zz_test", worker_id, info)

        found = await mgr._find_running_local_workers()
        ours = {k for k in found if k.startswith("zz_test")}
        assert ours == {"zz_test-live"}
    finally:
        for worker_id in entries:
            await unregister(client, "zz_test", worker_id)
        await client.aclose()
        fake_worker.kill()
        await fake_worker.wait()


# --------------------------------------------------------------------------- worker output

@pytest.mark.asyncio
async def test_long_output_lines_do_not_block_the_worker(tmp_path):
    """A line longer than the stream limit (64 KB) ended the log reader; the pipe
    filled up and the worker blocked on its next write (the API froze)."""
    pm = AsyncProcessManager(log_dir=tmp_path, file_logging_enabled=True)
    script = ("import sys, time\ntime.sleep(1.5)\n"
              "print('x' * 300000, flush=True)\n"
              "for i in range(2000): print('after', i, 'y' * 100, flush=True)\n"
              "print('done', flush=True)\n")
    info = await pm.start_process("chatty", [sys.executable, "-c", script])
    await asyncio.wait_for(info.process.wait(), timeout=20)   # used to hang here
    await asyncio.sleep(0.3)
    log = "".join(p.read_text() for p in tmp_path.glob("chatty_*.log"))
    assert "more bytes cut" in log and "after 1999" in log and "done" in log
    assert max(len(line) for line in log.splitlines()) < 20_000


def test_tasks_reach_the_api_of_their_own_serve(monkeypatch, tmp_path):
    """A python task calling GleitzeitClient() reached localhost:8000 - another
    Gleitzeit's when this one runs with --port-offset (found 0.5.9: a test
    server's planner task called the developer's server). serve gives its
    workers its API, the python handler passes it to the task - no token."""
    import asyncio as _asyncio
    from gleitzeit.core.async_process_manager import api_url_for
    from gleitzeit.handlers import python as py
    monkeypatch.delenv("GLEITZEIT_API_URL", raising=False)
    assert api_url_for("0.0.0.0", 8100) == "http://127.0.0.1:8100"
    assert api_url_for("10.0.0.5", 8000) == "http://10.0.0.5:8000"
    monkeypatch.setenv("GLEITZEIT_API_URL", "https://gz.example/api")
    assert api_url_for("0.0.0.0", 8100) == "https://gz.example/api"
    assert "GLEITZEIT_API_URL" in py._PASSTHROUGH_ENV
    assert not any("TOKEN" in k or "SECRET" in k for k in py._PASSTHROUGH_ENV)
