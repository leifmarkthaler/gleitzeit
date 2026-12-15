"""Run with test_auditor2_progress.py in the same disposable tree."""
import asyncio
import json
import time
import pytest
from test_auditor2_progress import (
    REDIS_URL, TEST_DB, redis, sh, TaskExecutionWorker, TaskStatus, TaskResult,
    worker, register, signals, SignalWorker, SIGNALS_ANNOUNCED, sweep, state,
)


@pytest.mark.redis
@pytest.mark.parametrize("expire", [False, True])
async def test_same_name_after_expiry(expire):
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf, name = "workflow-expiry-" + str(int(expire)), "wanted"
    key = f"signal:registry:{wf}:{name}"
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        w = worker(SignalWorker, "signal", r)
        a = await signals.deliver(r, wf, name, {"seq": 1}, registry_ttl=1 if expire else 60)
        await sweep(w)
        if expire:
            for _ in range(60):
                if not await r.exists(key):
                    break
                await asyncio.sleep(.05)
            await sweep(w)
        assert bool(await r.exists(key)) == (not expire)
        assert bool(await r.sismember(SIGNALS_ANNOUNCED, key)) == (not expire)
        b = await signals.deliver(r, wf, name, {"seq": 2}, registry_ttl=60)
        assert a and b and a != b
        await register(r, wf, wf + "-late")
        await sweep(w)
        assert await state(r, wf, wf + "-late") == b"completed"
        result = json.loads(await r.hget(sh.get_task_key(wf + "-late", wf), "result"))
        print("expired", expire, "delivered seq", result["payload"]["seq"])
        assert result["payload"]["seq"] == (2 if expire else 1)
    finally:
        await r.aclose()


@pytest.mark.redis
@pytest.mark.parametrize("arrival", ["early", "absent", "late"])
async def test_signal_deadline(arrival):
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf, t = "workflow-cut-" + arrival, "wait-" + arrival
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        w = worker(SignalWorker, "signal", r)
        tw = worker(TaskExecutionWorker, "task_execution", r)
        await tw.emit_task_waiting(t, wf, TaskResult(task_id=t, status=TaskStatus.WAITING,
            metadata={"signal_type": "wait", "signal_names": ["wanted"], "timeout": 1}))
        zset = sh.get_global_key("signal:timeouts")
        deadline = await r.zscore(zset, f"{wf}:{t}")
        assert deadline is not None and time.time() < deadline
        if arrival == "early":
            assert await signals.deliver(r, wf, "wanted", {"v": 1})
            assert time.time() < deadline
        await asyncio.sleep(max(0, deadline - time.time()) + .1)
        assert time.time() > deadline
        if arrival == "late":
            assert await signals.deliver(r, wf, "wanted", {"v": 2})
        # Same order as the leader loop after a delayed pass.
        await w._process_workflow_signals()
        await w._check_signal_timeouts()
        result = await state(r, wf, t)
        print("arrival", arrival, "outcome", result, "still due", bool(await r.zscore(zset, f"{wf}:{t}")))
        assert result == (b"completed" if arrival == "early" else b"failed")
    finally:
        await r.aclose()
