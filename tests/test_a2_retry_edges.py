"""Cut the task cancellation before scheduling. Check terminal duplicates and a full due page."""
import asyncio
import hashlib
import time
from unittest.mock import AsyncMock
from test_a2_contracts import config, pytest, REDIS_URL, TEST_DB, redis
from test_a2_redis_paths import timers, run_graph, cancel_task, TimerWorker
from test_stateless_retry import retry_env, failure
from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
from gleitzeit.core.sharding import default_sharding as sh

pytestmark=pytest.mark.redis


@pytest.mark.parametrize("cut", ["live","before","inside"])
async def test_cancel_before_scheduling(retry_env,cut):
    w,r,wf,tid,setup,_ = retry_env
    loader=WorkflowLoaderWorkerV2(config("workflow_loader"))
    await setup(loader._create_retry_config({"max_attempts":2,"delay":10,"backoff":"fixed","jitter":False}))
    key=sh.get_task_key(tid,wf)
    meta=sh.get_timer_key("metadata",wf,tid)
    index="{shard:0}:index:workflow_shards"
    await r.hset(key,mapping={"status":"running","workflow_id":wf,"execution_id":"active"})
    await r.hset(run_graph.TASK_WORKFLOW_INDEX,tid,wf)
    await r.hset(index,wf,str(sh.get_shard(wf)))
    msg=dict(failure(wf,tid,"HTTP 503 from fixture"),execution_id="active")
    accepted=[]
    async def cancel():
        result=await cancel_task(tid,redis=r)
        assert result["status"]=="cancelled" and await r.hget(key,"status")==b"cancelled"
        accepted.append(1)
    try:
        if cut=="before":
            await cancel()
        if cut=="inside":
            schedule=w._schedule_retry
            async def wrapped(*args,**kw):
                await cancel()
                return await schedule(*args,**kw)
            w._schedule_retry=wrapped
        assert await w._handle_task_failure(msg,"100-0")
        status=await r.hget(key,"status")
        timer=await r.exists(meta)
        print("CUT schedule",cut,"accepted",len(accepted),"state",status,"timer",timer)
        if cut=="live":
            assert status==b"scheduled" and timer
        else:
            assert accepted==[1]
            assert status==b"cancelled" and not timer
    finally:
        await r.hdel(run_graph.TASK_WORKFLOW_INDEX,tid)
        await r.hdel(index,wf)
        await r.zrem(timers.due_index_key(sh.get_shard(wf)),meta)


@pytest.mark.parametrize("repeat",[False,True])
async def test_permanent_replay(retry_env,repeat):
    w,r,wf,tid,setup,_=retry_env
    await setup()
    key=sh.get_task_key(tid,wf)
    await r.hset(key,mapping={"status":"running","workflow_id":wf,"execution_id":"active"})
    msg=dict(failure(wf,tid,"HTTP 400 from fixture"),execution_id="active")
    async def decide():
        assert await w._handle_task_failure(msg,"100-0")
        assert await r.hget(key,"status")==b"failed"
        return await r.hgetall(key),await w.retry_service.get_retry_metrics(wf)
    before=await decide()
    if repeat:
        await asyncio.sleep(.01)
    after=await decide() if repeat else before
    def changes(pair):
        a,b=pair
        return sorted(str(k) for k in set(a)|set(b) if a.get(k)!=b.get(k))
    diff=[changes(pair) for pair in zip(before,after)]
    ann=sum(data.get(b"workflow_id")==wf.encode() for _,data in
            await r.xrange(sh.get_stream_key("task:permanently_failed",wf)))
    print("CUT permanent",repeat,"changed fields / metrics",diff,"announcements",ann)
    assert ann>=1 and before==after


async def test_timer_full_page():
    r=redis.from_url(REDIS_URL,db=TEST_DB)
    wf="workflow-audit-fullpage"
    shard=sh.get_shard(wf)
    index=timers.due_index_key(shard)
    state=sh.get_workflow_key("state",wf)
    pending=sh.get_timer_key("pending",wf)
    keys=[]
    try:
        await r.hset(state,"status","running")
        now=time.time()
        for i in range(101):
            tid=f"page-{i}"
            due=now-10000+i
            key=await timers.schedule_timer(r,wf,tid,due,{"task_id":tid,"workflow_id":wf,
                                                   "timer_type":"sleep","wake_time":str(due)})
            assert key
            keys.append(key)
        pages=[]
        class Observe:
            def __getattr__(self,k):
                return getattr(r,k)
            async def zrangebyscore(self,*args,**kwargs):
                if len(pages)==2:
                    raise asyncio.CancelledError
                page=await r.zrangebyscore(*args,**kwargs)
                pages.append(page)
                return page
        worker=TimerWorker(config("timer"))
        worker.redis,worker.log_worker_error=Observe(),AsyncMock()
        await worker._load_lua_script()
        worker.lua_script+="\n-- test-only missing script in a full page\n"
        worker.lua_script_sha=hashlib.sha1(worker.lua_script.encode()).hexdigest()
        assert await r.script_exists(worker.lua_script_sha)==[False]
        stopped=False
        try:
            await worker._scan_shard_for_expired_timers(shard,now)
        except asyncio.CancelledError:
            stopped=True
        errors=[type(c.args[1]).__name__ for c in worker.log_worker_error.await_args_list]
        same=len(pages)==2 and pages[0]==pages[1]
        print("CUT due page",list(map(len,pages)),"same",same,"NOSCRIPT",errors.count("NoScriptError"),"stop",stopped)
        assert pages and len(pages[0])==100
        assert not (same and stopped and errors.count("NoScriptError")==200)
    finally:
        if keys:
            await r.zrem(index,*keys)
        await r.delete(state,pending,*keys)
        await r.aclose()
