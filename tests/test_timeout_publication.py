"""GPT-133 across signal implementations. Use scripts/test_stack.sh -n 0 only."""
import asyncio
import os
import time
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as redis

if not os.environ.get("TEST_STACK_ID") or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run via scripts/test_stack.sh in a disposable stack")

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core.models import TaskResult, TaskStatus
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.signal_worker import SignalWorker
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker


def worker(cls, role, client):
    instance = cls(WorkerConfig(worker_id="audit-" + role, worker_type=role, consumer_group="g"))
    instance.redis = client
    instance.event_store = AsyncMock()
    return instance


@pytest.mark.redis
@pytest.mark.parametrize("cut", ["clean", "before", "after"])
async def test_failure_notification(cut):
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf, task = "audit-133-" + cut, "task-" + cut
    index = sh.get_global_key("signal:timeouts")
    entry = f"{wf}:{task}"
    key = sh.get_task_key(task, wf)
    stream = sh.get_stream_key("task:failed", wf)
    reached = []

    class Interrupt:
        def __getattr__(self, attr):
            return getattr(r, attr)

        async def xadd(self, name, *args, **kwargs):
            if name in (stream, stream.encode()):
                reached.append((await r.hget(key, "status"), await r.zscore(index, entry)))
                if cut == "before":
                    raise RuntimeError("stop immediately before failure append")
                answer = await r.xadd(name, *args, **kwargs)
                if cut == "after":
                    raise RuntimeError("stop immediately after failure append")
                return answer
            return await r.xadd(name, *args, **kwargs)

    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        await worker(TaskExecutionWorker, "task_execution", r).emit_task_waiting(
            task, wf, TaskResult(task_id=task, status=TaskStatus.WAITING,
                metadata={"signal_type": "wait", "signal_names": ["wanted"], "timeout": 1}))
        deadline = await r.zscore(index, entry)
        assert deadline is not None
        assert await r.hget(key, "status") == b"waiting"
        await asyncio.sleep(max(0, deadline - time.time()) + .1)
        await worker(SignalWorker, "signal", Interrupt())._check_signal_timeouts()
        assert reached == [(b"failed", None)]
        fresh = worker(SignalWorker, "signal", r)
        for _ in range(2):
            await fresh._check_signal_timeouts()
        status = await r.hget(key, "status")
        messages = sum(data[b"task_id"] == task.encode() for _, data in await r.xrange(stream))
        print("GPT133", cut, "at append", reached, "after two passes", status, "messages", messages)
        assert status == b"failed"
        assert messages == 1, "failed timeout must publish one task:failed notification"
    finally:
        await r.aclose()
