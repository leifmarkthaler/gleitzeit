"""Crash recovery end to end: SIGKILL a worker of the running `gleitzeit serve`
at the wrong moment and check the run still completes correctly.

These kill real worker processes of the server the suite runs against - every
run on it is interrupted for a few seconds (and must recover: that is the
point). So they only run on request, alone:

    GLEITZEIT_CRASH_TESTS=1 pytest tests/test_crash_recovery.py -n0

The supervisor (`gleitzeit serve`) restarts a dead worker within ~5 s under
its old id; the restarted worker reads the messages it had not acknowledged.
"""

import asyncio
import os
import signal
import subprocess

import pytest

from gleitzeit.client import GleitzeitClient
from test_e2e import finish     # loads each completed task's result

from conftest import API_URL  # noqa: E402 (no default: a test server, conftest.py)

pytestmark = [
    pytest.mark.skipif(os.environ.get("GLEITZEIT_CRASH_TESTS") != "1",
                       reason="kills workers of the running server - set GLEITZEIT_CRASH_TESTS=1, run alone (-n0)"),
    pytest.mark.asyncio,
]


def pids(worker_type: str):
    """The processes of one worker type (`task_execution`, `dependency`, ...) of
    the serve under test - the one on REDIS_URL: another serve on this machine
    (a second instance, a developer's own) is left alone."""
    from conftest import REDIS_URL
    # ww: the whole command line - Linux's ps cut it at 80 characters (the
    # Redis URL is at its end: no worker found on GitHub's runners)
    out = subprocess.run(["ps", "axww", "-o", "pid=,command="], capture_output=True, text=True).stdout
    found = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if f"worker:config:{worker_type}-" in command and f"--redis-url {REDIS_URL}" in command:
            found.append(int(pid))
    return found


def kill(worker_type: str) -> int:
    found = pids(worker_type)
    assert found, f"no {worker_type} worker running - is `gleitzeit serve` up?"
    for pid in found:
        os.kill(pid, signal.SIGKILL)
    return len(found)


async def back(worker_type: str, count: int, timeout: float = 60):
    """Until the supervisor has restarted them."""
    for _ in range(int(timeout * 4)):
        if len(pids(worker_type)) >= count:
            await asyncio.sleep(3)                    # time to start reading again
            return
        await asyncio.sleep(0.25)
    raise AssertionError(f"{worker_type} workers were not restarted")


def py(name, code, deps=(), **extra):
    return {"name": name, "type": "python", "depends_on": list(deps),
            "params": {"code": code}, **extra}


async def tasks_of(c, wf):
    return {t["name"]: t for t in await c.get_workflow_tasks(wf)}


async def test_a_task_worker_killed_mid_task_runs_the_task_again(tmp_path):
    marker = tmp_path / "runs"
    code = (f"import pathlib, time\np = pathlib.Path({str(marker)!r})\n"
            f"p.write_text(p.read_text() + 'x' if p.exists() else 'x')\ntime.sleep(6)\n"
            f"result = len(p.read_text())")
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "crash-task-worker", "tasks": [
            py("slow", code), py("after", "result = inputs['slow'] * 10", deps=["slow"])]})).workflow_id
        for _ in range(120):                          # it is running: the marker is written
            if marker.exists():
                break
            await asyncio.sleep(0.25)
        assert marker.exists(), "the task did not start"
        workers = kill("task_execution")
        await back("task_execution", workers)
        status, tasks = await finish(c, wf, timeout=150)
    assert status == "completed", tasks
    assert marker.read_text() == "xx"                 # it ran again (at least once: twice here)
    assert tasks["slow"]["result"] == 2 and tasks["after"]["result"] == 20


async def test_a_dependency_worker_killed_during_a_map_leaves_a_correct_run():
    items = list(range(60))
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "crash-dependency-worker", "tasks": [
            {"name": "fan", "type": "python", "map": items, "max_items": 100,
             "params": {"code": "import time\ntime.sleep(0.2)\nresult = inputs['item'] * 2",
                        "inputs": {"item": "${item}"}}},
            py("total", "result = sum(x for x in inputs['fan'])", deps=["fan"])]})).workflow_id
        for delay in (0.3, 2.0, 2.0):                  # while it expands the map, then while items complete
            await asyncio.sleep(delay)
            if getattr(await c.get_workflow_status(wf), "status", None) not in ("running", "pending", None):
                break
            workers = kill("dependency")
            await back("dependency", workers)
        status, tasks = await finish(c, wf, timeout=150)
        state = await c.get_workflow_status(wf)
    instances = [n for n in tasks if n.startswith("fan[")]
    assert status == "completed", {n: t.get("status") for n, t in tasks.items() if t.get("status") != "completed"}
    assert len(instances) == len(items)               # expanded once - no item twice
    fan = tasks["fan"]
    assert fan.get("status") == "completed", {k: fan.get(k) for k in ("status", "error", "task_id")}
    assert fan["result"] == [i * 2 for i in items]
    assert tasks["total"]["result"] == sum(i * 2 for i in items)
    assert getattr(state, "completed_tasks", len(tasks)) == getattr(state, "total_tasks", len(tasks))


@pytest.mark.parametrize("seconds", [20, 45])
async def test_a_stalled_redis_is_ridden_out(seconds):
    """Redis stops answering for a while (a swapped-out Redis did, for minutes):
    the workers ride through it - 45 s is past their socket timeout (30 s) -
    none of them dies and the run completes with the right result. Within the
    socket timeout every task runs once; past it a task may run once more (at
    least once is the guarantee) and its second result is dropped. CLIENT PAUSE ... ALL holds every client's commands, as a stalled
    Redis would (DEBUG SLEEP is disabled by default since Redis 7)."""
    import time
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh
    from gleitzeit.core.task_record import attempts_key
    before = {t: sorted(pids(t)) for t in ("task_execution", "dependency", "retry", "workflow_loader")}
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": f"redis-stall-{seconds}", "tasks": [
            {"name": "fan", "type": "python", "map": list(range(20)),
             "params": {"code": "import time\ntime.sleep(1)\nresult = inputs['item'] * 2",
                        "inputs": {"item": "${item}"}}},
            py("total", "result = sum(inputs['fan'])", deps=["fan"])]})).workflow_id
        await asyncio.sleep(3)                                    # items are running
        r = aioredis.from_url(REDIS_URL)
        await r.execute_command("CLIENT", "PAUSE", seconds * 1000, "ALL")
        await r.aclose()
        t = time.time()
        # this probe waits out the pause - redis-py 8 gives every connection a 5 s
        # socket timeout by default (6.x: none)
        r = aioredis.from_url(REDIS_URL, socket_timeout=seconds + 30)
        await r.ping()                                            # held until the pause ends
        assert time.time() - t > seconds - 2
        status, tasks = await finish(c, wf, timeout=300)
        from gleitzeit.core.task_record import get_attempts
        attempts = {name: await get_attempts(r, wf, t["task_id"]) for name, t in tasks.items()
                    if name.startswith("fan[")}
        await r.aclose()
    assert status == "completed", tasks
    assert tasks["total"]["result"] == sum(x * 2 for x in range(20))     # a second result was dropped
    assert {t: sorted(pids(t)) for t in before} == before           # no worker died
    counts = {name: len(a) for name, a in attempts.items()}
    twice = {name: [(x.get("status"), (x.get("error") or "")[:80]) for x in a]
             for name, a in attempts.items() if len(a) > 1}
    if seconds < 30:
        # shorter than the workers' socket timeout (30 s): nothing times out
        assert set(counts.values()) <= {1}, twice
    else:
        # longer: a worker cannot report or acknowledge in time, and the task may
        # run again - at least once is the guarantee (docs/guarantees.md); seen on
        # CI's runners, not on a laptop. At most once more; its result dropped.
        assert set(counts.values()) <= {1, 2}, twice
        if twice:
            print(f"ran twice during the {seconds} s stall: {twice}")


async def test_a_wait_rides_out_the_api_going_away():
    """The API is gone for ~15 s (its worker killed again and again; the
    supervisor starts it each time) while a client waits for a run: the wait
    goes on and returns the run's end - it used to end with "Cannot connect
    to host" (a server restart takes 15-30 s)."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "wait-through-api-restart", "tasks": [
            {"name": "pause", "type": "timer", "method": "timer/sleep", "params": {"duration": 25}},
            py("after", "result = 'survived'", deps=["pause"])]})).workflow_id
        waiting = asyncio.create_task(c.wait_for_workflow(wf, timeout=180, poll_interval=0.5))
        await asyncio.sleep(2)
        workers = kill("api")
        # away for ~15 s - longer than the client's own request retries (3 tries
        # within ~3 s, which a single restart fits into): kill it again as
        # often as the supervisor brings it back
        until = asyncio.get_event_loop().time() + 15
        while asyncio.get_event_loop().time() < until:
            if pids("api"):
                kill("api")
            await asyncio.sleep(0.2)
        gone = False
        import aiohttp
        try:                                          # the API is really away for a moment (one try, no retries)
            async with aiohttp.ClientSession() as probe:
                async with probe.get(f"{API_URL}/health/", timeout=aiohttp.ClientTimeout(total=2)):
                    pass
        except (aiohttp.ClientError, asyncio.TimeoutError):
            gone = True
        await back("api", workers)
        status = await waiting
        tasks = await tasks_of(c, wf)
        after = await c.get_task_result(tasks["after"]["task_id"], wf)
    assert gone, "the API answered right after its worker was killed - nothing was tested"
    assert status.status == "completed" and after == "survived"


async def test_a_dependency_worker_killed_while_a_replay_reuses_items(tmp_path):
    """A replay compares 60 map items with the original's by input and reuses
    them (each reuse is one Lua script); the dependency worker is killed while
    it does: every item is reused exactly once, none runs again, the counters
    agree."""
    marker = tmp_path / "ran"
    items = list(range(60))

    def definition(load_code):
        return {"name": "crash-replay-reuse", "tasks": [
            py("load", load_code),
            {"name": "fan", "type": "python", "depends_on": ["load"], "map": "${load}", "max_items": 100,
             "params": {"code": f"import pathlib\nwith open({str(marker)!r}, 'a') as f: f.write('x')\n"
                                "result = inputs['item'] * 2",
                        "inputs": {"item": "${item}"}}},
            py("total", "result = sum(inputs['fan'])", deps=["fan"])]}
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(definition(f"result = {items}"))).workflow_id
        assert (await finish(c, wf, timeout=150))[0] == "completed"
        assert len(marker.read_text()) == len(items)
        # load's code changes, its output not: the map runs again, its items are checked
        replay = await c.replay_workflow(wf, workflow=definition(f"result = {items}  # same"))
        killed = 0
        for delay in (0.3, 1.0, 1.0):
            await asyncio.sleep(delay)
            if getattr(await c.get_workflow_status(replay["workflow_id"]), "status", None) not in ("running", "pending", None):
                break
            workers = kill("dependency")
            killed += 1
            await back("dependency", workers)
        assert killed, "the replay finished before a worker was killed - nothing was tested"
        status, tasks = await finish(c, replay["workflow_id"], timeout=150)
        state = await c.get_workflow_status(replay["workflow_id"])
    instances = [n for n in tasks if n.startswith("fan[")]
    assert status == "completed", {n: t.get("status") for n, t in tasks.items() if t.get("status") != "completed"}
    assert len(instances) == len(items)                                   # expanded once
    assert len(marker.read_text()) == len(items)                          # no item ran again
    assert tasks["total"]["result"] == sum(i * 2 for i in items)
    assert getattr(state, "completed_tasks", len(tasks)) == getattr(state, "total_tasks", len(tasks))
