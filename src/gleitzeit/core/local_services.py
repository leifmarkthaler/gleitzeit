"""
Find and stop the Gleitzeit processes running on this machine.

Used by `gleitzeit stop` and `gleitzeit serve --restart`.

A process counts as Gleitzeit only if its arguments say so exactly - never because
the word "gleitzeit" appears somewhere in its command line (which matched editors,
pytest runs, and anything started from a folder named "gleitzeit ..."):

- supervisor: `.../gleitzeit serve ...` or `python -m gleitzeit.cli.main serve ...`
- worker:     `python -m gleitzeit.workers.<module> ...`
- legacy:     `python -m gleitzeit.cli.main orchestrator start` (0.0.7 orchestrator)

Only processes of the current user are considered, and the calling process and its
ancestors are always excluded.

Stopping works top-down: supervisors get SIGTERM first, which makes `serve` shut its
own workers down cleanly (process groups, registry cleanup). Whatever is left
afterwards (workers orphaned by a crashed or killed `serve`) is signalled directly,
per process group, and SIGKILLed after the timeout.
"""

from __future__ import annotations

import os
import signal
import socket
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, List, Optional, Sequence, Set

import psutil
from .worker_registry import list_workers_sync

WORKER_MODULE_PREFIX = "gleitzeit.workers."
CLI_MODULE = "gleitzeit.cli.main"


@dataclass
class LocalProcess:
    pid: int
    kind: str  # "supervisor" | "worker" | "legacy"
    cmdline: List[str]

    @property
    def label(self) -> str:
        if self.kind == "worker":
            module = _module_arg(self.cmdline) or "?"
            return module.replace(WORKER_MODULE_PREFIX, "")
        return " ".join(self.cmdline[1:4])


@dataclass
class StopReport:
    stopped: List[LocalProcess] = field(default_factory=list)
    killed: List[LocalProcess] = field(default_factory=list)
    still_running: List[LocalProcess] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.still_running


# --------------------------------------------------------------------------- classification

def _module_arg(cmdline: Sequence[str]) -> Optional[str]:
    """The module passed via `-m`, if any."""
    try:
        return cmdline[list(cmdline).index("-m") + 1]
    except (ValueError, IndexError):
        return None


def classify(cmdline: Sequence[str]) -> Optional[str]:
    """Return "supervisor", "worker", "legacy" or None for a process command line."""
    if not cmdline:
        return None
    args = list(cmdline)
    module = _module_arg(args)

    if module and module.startswith(WORKER_MODULE_PREFIX):
        return "worker"

    if module == CLI_MODULE:
        rest = args[args.index("-m") + 2:]
        if rest[:1] == ["serve"]:
            return "supervisor"
        if rest[:2] == ["orchestrator", "start"]:
            return "legacy"
        return None

    # Console script: <python> /path/to/bin/gleitzeit serve ...  (or bin/gleitzeit serve ...)
    for i, arg in enumerate(args[:2]):
        if os.path.basename(arg) == "gleitzeit" and args[i + 1:i + 2] == ["serve"]:
            return "supervisor"
    return None


def _excluded_pids() -> Set[int]:
    """The calling process and all of its ancestors."""
    pids = {os.getpid()}
    try:
        for parent in psutil.Process().parents():
            pids.add(parent.pid)
    except psutil.Error:
        pass
    return pids


def find_local_processes(exclude: Optional[Iterable[int]] = None) -> List[LocalProcess]:
    """All Gleitzeit supervisors/workers of the current user on this machine."""
    excluded = _excluded_pids() | set(exclude or ())
    try:
        me = psutil.Process().username()
    except psutil.Error:
        me = None

    found = []
    for proc in psutil.process_iter(["pid", "cmdline", "username", "status"]):
        try:
            if proc.info["pid"] in excluded or proc.info["status"] == psutil.STATUS_ZOMBIE:
                continue
            if me is not None and proc.info["username"] != me:
                continue
            kind = classify(proc.info["cmdline"] or [])
            if kind:
                found.append(LocalProcess(proc.info["pid"], kind, list(proc.info["cmdline"])))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


# --------------------------------------------------------------------------- stopping

def _signal(p: LocalProcess, sig: int) -> None:
    """Signal a worker's whole process group if it leads one, otherwise just the process.

    Workers started by `serve` run in their own session (pgid == pid), so this also
    reaches their children (e.g. subprocess-pool executors). Supervisors are signalled
    individually: they share the terminal's process group.
    """
    try:
        if p.kind != "supervisor" and os.getpgid(p.pid) == p.pid:
            os.killpg(p.pid, sig)
        else:
            os.kill(p.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _alive(pids: Iterable[int]) -> Set[int]:
    alive = set()
    for pid in pids:
        try:
            if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                alive.add(pid)
        except psutil.NoSuchProcess:
            pass
    return alive


def _wait_gone(procs: List[LocalProcess], timeout: float) -> List[LocalProcess]:
    deadline = time.monotonic() + timeout
    remaining = {p.pid for p in procs}
    while remaining and time.monotonic() < deadline:
        remaining = _alive(remaining)
        if remaining:
            time.sleep(0.2)
    remaining = _alive(remaining)
    return [p for p in procs if p.pid in remaining]


def stop_local_services(
    timeout: float = 10.0,
    force: bool = False,
    echo: Callable[[str], None] = lambda _: None,
) -> StopReport:
    """Stop every Gleitzeit supervisor and worker of this user on this machine."""
    report = StopReport()
    sig = signal.SIGKILL if force else signal.SIGTERM

    # 1. Supervisors first - `serve` stops its own workers cleanly on SIGTERM.
    supervisors = [p for p in find_local_processes() if p.kind == "supervisor"]
    if supervisors:
        echo(f"   Stopping {len(supervisors)} serve process(es): {', '.join(str(p.pid) for p in supervisors)}")
        for p in supervisors:
            _signal(p, sig)
        # serve needs up to `timeout` for its own workers, plus a margin
        left = _wait_gone(supervisors, timeout + 5)
        report.stopped += [p for p in supervisors if p not in left]
        for p in left:
            echo(f"   serve PID {p.pid} did not exit - killing it")
            _signal(p, signal.SIGKILL)
            report.killed.append(p)

    # 2. Anything left: orphaned workers (serve crashed or was killed) and legacy processes.
    others = [p for p in find_local_processes() if p.kind != "supervisor"]
    if others:
        echo(f"   Stopping {len(others)} worker process(es) not managed by a running serve")
        for p in others:
            _signal(p, sig)
        left = _wait_gone(others, 0.5 if force else timeout)
        report.stopped += [p for p in others if p not in left]
        for p in left:
            _signal(p, signal.SIGKILL)
            report.killed.append(p)

    # 3. Verify
    time.sleep(0.3)
    report.still_running = find_local_processes()
    return report


# --------------------------------------------------------------------------- registry cleanup

def clean_local_registry(redis_url: str) -> int:
    """Remove registry entries of this host whose process no longer exists.

    Only entries of this machine are touched, so workers of other hosts in a
    multi-machine setup stay registered.
    """
    import redis

    host = socket.gethostname()
    client = redis.Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=2)
    deleted = 0
    for info in list_workers_sync(client):
        key = info["key"]
        if info.get("host") != host:
            continue
        try:
            pid = int(info.get("pid", 0))
        except ValueError:
            pid = 0
        if pid and _alive([pid]):
            continue
        worker_id = info.get("worker_id")
        keys = [key] + ([f"{{shard:0}}:worker:metrics:{worker_id}"] if worker_id else [])
        deleted += client.delete(*keys)

    # Service registry entries written by `serve` (pid of the started process)
    for key in client.scan_iter(match="service:registry:*", count=1000):
        try:
            pid = int(client.hget(key, "pid") or 0)
        except ValueError:
            pid = 0
        if pid and not _alive([pid]):
            deleted += client.delete(key)
    return deleted


# The old instance/machine registry (removed in 0.5.6 - core/instance.py,
# core/process_manager.py): its keys, written at every `serve` start and never
# removed. Exact patterns - nothing else uses these names.
LEGACY_REGISTRY_PATTERNS = (
    "instance:registry", "instance:*:info", "instance:*:process:*",
    "machine:registry", "machine:*:info", "machine:*:instances", "machine:*:ports",
    "datacenter:*:machines", "rack:*:machines",
    "port:allocated:*", "port:instance:*", "service:ownership:*",
)
LEGACY_REMOVED_FLAG = "gleitzeit:legacy_registry_removed"


async def remove_legacy_registry(client) -> int:
    """Delete the old registry's keys once (a flag marks it done). The
    `service:registry:*` hashes stay - the Redis monitor and the Loki exporter
    still keep theirs; only the old registry's sets of that name go."""
    if await client.exists(LEGACY_REMOVED_FLAG):
        return 0
    removed = 0
    for pattern in LEGACY_REGISTRY_PATTERNS:
        keys = [k async for k in client.scan_iter(match=pattern, count=1000)]
        if keys:
            removed += await client.delete(*keys)
    async for key in client.scan_iter(match="service:registry:*", count=1000):
        if (await client.type(key)) in (b"set", "set"):          # the old per-type sets
            removed += await client.delete(key)
    await client.set(LEGACY_REMOVED_FLAG, "0.5.6")
    return removed
