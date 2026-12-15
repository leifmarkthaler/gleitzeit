"""Redis-backed retry, deferred result, time and registration probes."""
from test_a2_contracts import (redis, pytest, REDIS_URL, TEST_DB, Task, config,
                               TaskStatus, TaskExecutionWorker)
from test_a2_redis_paths import task_state
import inspect
import time
from unittest.mock import AsyncMock
from gleitzeit.api.routes.tasks import cancel_task
from gleitzeit.core import worker_registry, handler_defaults as hd
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import start_attempt
from gleitzeit.handlers.timer import TimerHandler
from gleitzeit.handlers.signal import SignalHandler
from gleitzeit.workers.timer_worker import TimerWorker
from test_stateless_retry import retry_env, failure

pytestmark = pytest.mark.redis
PER_WORKER = "worker_id" in inspect.signature(hd.publish).parameters


async def publish(r, proto, spec, wid):
    if PER_WORKER:
        await hd.publish(r,proto,spec,wid)
    else:
        await hd.publish(r,proto,spec)


@pytest.mark.parametrize("attempts,repeat", [(2,False),(2,True),(3,True)])
async def test_failure_redelivery(retry_env,attempts,repeat):
    w,r,wf,tid,setup,_ = retry_env
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    from gleitzeit.core import run_graph
    loader=WorkflowLoaderWorkerV2(config("workflow_loader"))
    policy=loader._create_retry_config({"max_attempts":attempts,"delay":10,"backoff":"fixed","jitter":False})
    await setup(policy)
    assert (await run_graph.task(r,wf,tid))["retry"]["max_retries"]==attempts-1
    w.retry_service._check_budget=AsyncMock(wraps=w.retry_service._check_budget)
    key = sh.get_task_key(tid,wf)
    meta = sh.get_timer_key("metadata",wf,tid)
    stream = sh.get_stream_key("task:failed",wf)
    await r.hset(key, mapping={"execution_id":"active","status":"running"})
    msg = dict(failure(wf,tid,"HTTP 503 from fixture"),execution_id="active")
    group="a2-"+tid
    w.config.consumer_group=group
    await r.xgroup_create(stream,group,id="$",mkstream=True)
    mid = await r.xadd(stream,msg)
    async def consume(which,fail_ack=False):
        rows=await r.xreadgroup(group,"owner",{stream:which},count=1)
        assert rows and rows[0][1][0][0]==mid
        class InterruptAck:
            def __getattr__(self,k):
                return getattr(r,k)
            async def xack(self,*args):
                cuts.append(True)
                raise ConnectionError("controlled stop before ACK")
        cuts=[]
        try:
            if fail_ack:
                w.redis=InterruptAck()
            await w._process_with_semaphore(stream,mid.decode(),rows[0][1][0][1])
        finally:
            w.redis=r
        assert bool(cuts)==fail_ack
        assert (await r.xpending(stream,group))["pending"]==int(fail_ack)
    await consume(">",repeat)
    origin = await r.hgetall(meta)
    assert origin and await r.hget(key,"status")==b"scheduled"
    before = await w.retry_service.get_retry_metrics(wf)
    if repeat:
        await consume("0")
    after = await w.retry_service.get_retry_metrics(wf)
    status = await r.hget(key,"status")
    permanent = await r.sismember(sh.get_workflow_key("tasks:failed",wf),tid)
    print("RETRY",attempts,repeat,"state",status,"permanent",permanent,"same timer",
          origin==await r.hgetall(meta),"retries",before["total_retries"],after["total_retries"],
          "budget calls",w.retry_service._check_budget.await_count)
    assert await r.hget(key,"retry_count")==b"1"
    assert status==b"scheduled" and not permanent and origin==await r.hgetall(meta)
    assert before==after and w.retry_service._check_budget.await_count==1, "one failure was counted twice"


@pytest.mark.parametrize("kind", ["timer","signal"])
@pytest.mark.parametrize("when", ["before","between"])
async def test_cancel_during_handoff(kind,when):
    r = redis.from_url(REDIS_URL,db=TEST_DB)
    try:
        wf,tid,key = await task_state(r,"handoff-"+kind+"-"+when,"running")
        worker = TaskExecutionWorker(config("task_execution",[kind]))
        worker.redis,worker.event_store = r,AsyncMock()
        await start_attempt(r,wf,tid,"task_execution-1@audit","original")
        handler,method,params = ((TimerHandler(),"timer/sleep",{"duration":10}) if kind=="timer"
                                 else (SignalHandler(),"signal/wait",{"signal_name":"done"}))
        t=Task(id=tid,workflow_id=wf,protocol=kind+"/v1",name="wait",method=method,params=params)
        result=await handler.execute(t)
        assert result.status in (TaskStatus.SCHEDULED,TaskStatus.WAITING)
        calls=[]
        async def cancel():
            answer=await cancel_task(tid,redis=r)
            assert answer["status"]=="cancelled" and await r.hget(key,"status")==b"cancelled"
            calls.append(True)
        if when=="before":
            await cancel()
        else:
            fn="emit_task_scheduled" if kind=="timer" else "emit_task_waiting"
            original=getattr(worker,fn)
            async def cut(*a,**kw):
                await cancel()
                return await original(*a,**kw)
            setattr(worker,fn,cut)
        assert await worker.handle_execution_result(tid,wf,kind+"/v1",result)
        assert calls==[True]
        handoff=await r.hget(key,"status")
        if kind=="timer":
            timer=TimerWorker(config("timer"))
            timer.redis,timer.event_store=r,AsyncMock()
            await timer._load_lua_script()
            await timer._scan_shard_for_expired_timers(sh.get_shard(wf),time.time()+30)
        status=await r.hget(key,"status")
        print("FINISH",kind,when,"handoff",handoff,"final",status)
        assert handoff==status==b"cancelled"
    finally:
        await r.aclose()


@pytest.mark.parametrize("active",[True,False])
async def test_stopped_worker_defaults(active):
    r=redis.from_url(REDIS_URL,db=TEST_DB)
    try:
        wid="task_execution-77@audit"
        await worker_registry.register(r,"task_execution",wid,{"worker_id":wid})
        await publish(r,"audit/v1",{"always":{"model":"a"}},wid)
        if not active:
            await worker_registry.unregister(r,"task_execution",wid)
        assert bool(await hd.current(r,"audit/v1"))==(active or not PER_WORKER)
        print("NOTICE active",active,"defaults present",bool(await r.hexists(hd.DEFAULTS_KEY,"audit/v1|"+wid if PER_WORKER else "audit/v1")),
              "hash ttl",await r.ttl(hd.DEFAULTS_KEY))
    finally:
        await r.aclose()


async def test_heartbeat_with_no_current_spec():
    r=redis.from_url(REDIS_URL,db=TEST_DB)
    try:
        wid="task_execution-21@audit"
        await worker_registry.register(r,"task_execution",wid,{"worker_id":wid})
        await publish(r,"vllm/v1",{"if_unset":{"model":"old"}},wid)
        await worker_registry.unregister(r,"task_execution",wid)
        if PER_WORKER:
            assert not await hd.current(r,"vllm/v1")
        await worker_registry.register(r,"task_execution",wid,{"worker_id":wid})
        await publish(r,"vllm/v1",None,wid)
        live=await hd.current(r,"vllm/v1")
        print("NOTICE same worker id, removed defaults",live)
        assert not live, "a live replacement inherited the departed process's published spec"
    finally:
        await r.aclose()
