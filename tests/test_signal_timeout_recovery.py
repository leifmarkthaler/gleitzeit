"""
M91-16 (GPT-128): a timeout interrupted after its deadline left the timeout index is finished by
the next pass (the settling set), and a late signal never completes the wait meanwhile - here
cut inside the settlement too, after the wait's registration was removed.
"""

import asyncio
import time

import pytest

from test_auditor2_progress import (REDIS_URL, TEST_DB, redis, sh, signals, SignalWorker,
                                    TaskExecutionWorker, TaskResult, TaskStatus, worker, sweep, state)


@pytest.mark.redis
async def test_a_timeout_cut_after_its_registration_was_removed_still_fails_the_wait():
    wf, t = "workflow-timeout-cut", "short"
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    meta_key = sh.get_signal_key("metadata", wf, t).encode()
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        tw = worker(TaskExecutionWorker, "task_execution", r)
        await tw.emit_task_waiting(t, wf, TaskResult(task_id=t, status=TaskStatus.WAITING,
            metadata={"signal_type": "wait", "signal_names": ["wanted"], "timeout": 1}))
        deadline = await r.zscore(sh.get_global_key("signal:timeouts"), f"{wf}:{t}")
        assert float(await r.hget(meta_key, "deadline")) == pytest.approx(deadline)
        await asyncio.sleep(max(0., deadline - time.time()) + .1)

        class Stop(Exception):
            pass

        class AfterDelete:
            def __getattr__(self, attr):
                return getattr(r, attr)

            async def delete(self, *keys):
                done = await r.delete(*keys)
                if meta_key in keys:
                    raise Stop("lost worker inside the settlement")
                return done

        await worker(SignalWorker, "signal", AfterDelete())._check_signal_timeouts()
        assert await state(r, wf, t) == b"waiting" and not await r.exists(meta_key)
        assert await signals.deliver(r, wf, "wanted", {"late": True})
        sw = worker(SignalWorker, "signal", r)
        await sweep(sw)
        await sw._check_signal_timeouts()
        assert await state(r, wf, t) == b"failed"
        assert not await r.smembers(sh.get_global_key("signal:timeouts:settling"))
    finally:
        await r.aclose()
