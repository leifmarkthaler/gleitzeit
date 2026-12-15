"""Signal delivery and cancellation checks for the Docker test stack."""
import os
import asyncio
import json
from unittest.mock import AsyncMock
import pytest
import redis.asyncio as redis
if not (os.environ.get("GLEITZEIT_REQUIRE_TEST_REDIS") == "1" or os.environ.get("TEST_STACK_ID")) or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run via scripts/test_stack.sh")
from conftest import API_URL, TEST_DB, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import signals
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.models import TaskResult, TaskStatus
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
from gleitzeit.workers.signal_worker import SignalWorker, SIGNALS_ANNOUNCED
from test_e2e import flaky_server, sig


def worker(cls,role,r):
    w = cls(WorkerConfig(worker_id="audit-"+role,worker_type=role,consumer_group="g"))
    w.redis = r
    w.event_store = AsyncMock()
    return w


async def register(r,wf,t):
    task = worker(TaskExecutionWorker, "task_execution", r)
    await task.emit_task_waiting(t,wf,TaskResult(task_id=t,status=TaskStatus.WAITING,
            metadata={"signal_type":"wait","signal_names":["wanted"]}))
    assert await r.sismember(sh.get_signal_key("waiters",wf,"wanted"),t)


async def state(r,wf,t):
    return await r.hget(sh.get_task_key(t,wf),"status")


async def sweep(w):
    # Rebuild the announcements and process them again as in the worker.
    await w._reindex()
    await w._process_workflow_signals()
    await w._process_workflow_signals()


@pytest.mark.redis
@pytest.mark.parametrize("prefix",[999,1000])
async def test_delivery_beyond_prefix(prefix):
    r = redis.from_url(REDIS_URL,db=TEST_DB)
    wf, t = "workflow-mail-"+str(prefix), "task-"+str(prefix)
    try:
        await r.hset(sh.get_workflow_key("state",wf),"status","running")
        await register(r,wf,t)
        w = worker(SignalWorker,"signal",r)
        for i in range(prefix):
            await signals.deliver(r,wf,"later",{"n":i})
        mid = await signals.deliver(r,wf,"wanted",{"v":10})
        assert mid
        await sweep(w)
        status = await state(r,wf,t)
        key = f"signal:registry:{wf}:wanted"
        mail = await r.xrange(sh.get_workflow_key("signals",wf),min=mid,max=mid)
        print("prefix",prefix,"wanted retained",bool(mail),"registry",await r.exists(key),
              "indexed",await r.sismember(SIGNALS_ANNOUNCED,key),"status",status)
        assert status==b"completed" and not mail
    finally:
        await r.aclose()


@pytest.mark.redis
@pytest.mark.parametrize("overlap",[False,True])
async def test_arrival_during_cleanup(overlap):
    r = redis.from_url(REDIS_URL,db=TEST_DB)
    wf = "workflow-arrival-"+str(int(overlap))
    try:
        await r.hset(sh.get_workflow_key("state",wf),"status","running")
        await register(r,wf,"one")
        w = worker(SignalWorker,"signal",r)
        first = await signals.deliver(r,wf,"wanted",{"sequence":1})
        original = w._handle_signal
        accepted = []
        async def hook(*a,**kw):
            await original(*a,**kw)
            if overlap:
                accepted.append(await signals.deliver(r,wf,"wanted",{"sequence":2}))
        w._handle_signal = hook
        key = f"signal:registry:{wf}:wanted"
        await w._deliver(wf,"wanted",key.encode())
        w._handle_signal = original
        if not overlap:
            accepted.append(await signals.deliver(r,wf,"wanted",{"sequence":2}))
        assert await state(r,wf,"one")==b"completed"
        assert first and len(accepted)==1 and accepted[0] and accepted[0]!=first
        await register(r,wf,"two")
        await sweep(w)
        status = await state(r,wf,"two")
        print("overlap",overlap,"remaining",await r.xlen(sh.get_workflow_key("signals",wf)),
              "registry",await r.exists(key),"indexed",await r.sismember(SIGNALS_ANNOUNCED,key),"status",status)
        assert status==b"completed"
        value=json.loads(await r.hget(sh.get_task_key("two",wf),"result"))
        assert value["payload"]["sequence"]==2
    finally:
        await r.aclose()


@pytest.mark.api
@pytest.mark.parametrize("cancel",[False,True])
async def test_cancel_during_retry_delay(flaky_server,cancel):
    url,hits=flaky_server
    r=redis.from_url(REDIS_URL)
    try:
        async with GleitzeitClient(API_URL) as c:
            jobs=[{"name":"fetch","type":"http","retry":{"max_attempts":3,"delay":3,"backoff":"fixed","jitter":False},
                   "params":{"url":url+"/audit"}},
                  sig("hold","signal/wait",signal_name="hold",timeout=60)]
            wf=(await c.submit_workflow({"name":"cancel-delay","tasks":jobs})).workflow_id
            try:
                tid=None
                for _ in range(160):
                    tasks=await c.get_workflow_tasks(wf)
                    tid=next((x["task_id"] for x in tasks if x["name"]=="fetch" and x["status"]=="scheduled"),None)
                    if tid:
                        break
                    await asyncio.sleep(.075)
                assert tid and hits["/audit"]==1, (hits["/audit"],[(t["name"],t["status"]) for t in tasks])
                if cancel:
                    reply=await c.cancel_task(tid)
                    assert reply["status"]=="cancelled"
                    for _ in range(30):
                        if await r.sismember(sh.get_workflow_key("tasks:cancelled",wf),tid):
                            break
                        await asyncio.sleep(.04)
                    assert await r.sismember(sh.get_workflow_key("tasks:cancelled",wf),tid)
                    assert await state(r,wf,tid)==b"cancelled" and hits["/audit"]==1
                for _ in range(80):
                    if hits["/audit"]>=2:
                        break
                    await asyncio.sleep(.1)
                print("cancel",cancel,"server calls",hits["/audit"],"state",await state(r,wf,tid),
                      "counted cancelled",await r.sismember(sh.get_workflow_key("tasks:cancelled",wf),tid))
                assert hits["/audit"]==(1 if cancel else 2), "unexpected handler invocation after cancellation"
            finally:
                try:
                    await c.cancel_workflow(wf)
                except Exception:
                    pass
    finally:
        await r.aclose()
