"""Use with test_a2_contracts.py inside the disposable stack."""
import asyncio
import hashlib
import time
from unittest.mock import AsyncMock
from test_a2_contracts import (redis, pytest, web, REDIS_URL, TEST_DB,
    TaskExecutionWorker, Task, config, TaskStatus)
from gleitzeit.core import timers, run_graph, concurrency
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.api.routes.tasks import cancel_task
from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler
from gleitzeit.workers.timer_worker import TimerWorker

pytestmark = pytest.mark.redis


async def task_state(r, label, status):
    wf, task = "workflow-a2-" + label, "a2-" + label
    key = sh.get_task_key(task, wf)
    await r.hset(sh.get_workflow_key("state", wf), "status", "running")
    await r.hset(key, mapping={"workflow_id":wf,"status":status,"execution_id":"original"})
    await r.hset(run_graph.TASK_WORKFLOW_INDEX, task, wf)
    await r.hset("{shard:0}:index:workflow_shards", wf, str(sh.get_shard(wf)))
    return wf, task, key


@pytest.mark.parametrize("cut", ["no-cancel","after-queue","before-queue"])
async def test_cancel_at_queue_boundary(cut):
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf, tid, key = await task_state(r,cut,"running")
    name = "audit-" + cut
    slot_key = concurrency.PREFIX + "openai:" + name
    requests = []
    async def echo(req):
        requests.append(await r.hget(key,"status"))
        return web.json_response({"model":"tiny","choices":[{"message":{"role":"assistant","content":"ok"}}]})
    app = web.Application()
    app.router.add_post("/{path:.*}",echo)
    runner = web.AppRunner(app)
    await runner.setup()
    calls = []
    async def cancel():
        answer = await cancel_task(tid, redis=r)
        assert answer["status"]=="cancelled"
        assert await r.hget(key,"status")==b"cancelled"
        calls.append("cancelled")
    try:
        site = web.TCPSite(runner,"127.0.0.1",0)
        await site.start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        h = OpenAICompatibleHandler({"endpoints":{name:{"base_url":url,"max_concurrent":1}}})
        class Between:
            def __getattr__(self, attr):
                return getattr(r,attr)
            async def eval(self, script, *args):
                result = await r.eval(script,*args)
                if script==concurrency._ACQUIRE and result==0 and cut=="before-queue" and not calls:
                    await cancel()
                return result
        h.attach_redis(Between())
        worker = TaskExecutionWorker(config("task_execution",["openai"]))
        worker.redis = r
        t = Task(id=tid, workflow_id=wf, name="ask", protocol="openai/v1", method="openai/chat",
                 params={"model":"tiny","prompt":"one"})
        holder = concurrency.Slots()
        holder.attach_redis(r)
        async with holder.slot("openai:"+name,1):
            proc = asyncio.create_task(worker._execute_cancellable(h,t,tid,wf,"original"))
            for _ in range(50):
                if await r.hget(key,"status")==b"queued" or proc.done():
                    break
                await asyncio.sleep(.01)
            assert await r.hget(key,"status")==b"queued" or (calls and await r.hget(key,"status")==b"cancelled")
            if cut=="after-queue":
                await cancel()
        result = await asyncio.wait_for(proc, 4)
        status = await r.hget(key,"status")
        print("QUEUE",cut,calls,"requests",requests,"state",status,"result",result.status if result else None)
        assert await r.zcard(slot_key)==0
        if cut=="no-cancel":
            assert len(requests)==1 and result.status==TaskStatus.COMPLETED
        else:
            assert calls==["cancelled"]
            assert not requests and status==b"cancelled"
    finally:
        await runner.cleanup()
        await r.aclose()


@pytest.mark.parametrize("cold", [False,True])
async def test_timer_script_cache(cold):
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    try:
        wf,tid,key = await task_state(r, "cache-"+str(cold),"scheduled")
        w = TimerWorker(config("timer"))
        w.redis, w.event_store, w.log_worker_error = r, AsyncMock(), AsyncMock()
        await w._load_lua_script()
        # Equivalent script with a distinct SHA avoids clearing any Redis script cache.
        if cold:
            w.lua_script += "\n-- auditor cold cache "+tid+"\n"
            w.lua_script_sha = hashlib.sha1(w.lua_script.encode()).hexdigest()
            assert await r.script_exists(w.lua_script_sha)==[False]
        now = time.time()
        meta = {b"task_id":tid.encode(),b"workflow_id":wf.encode(),
                b"timer_type":b"sleep",b"wake_time":str(now-1).encode()}
        await timers.schedule_timer(r,wf,tid,now-1,meta)
        shard = sh.get_shard(wf)
        counts = []
        for i in range(3):
            counts.append(await w._scan_shard_for_expired_timers(shard,now+i))
        status = await r.hget(key,"status")
        errors = [type(c.args[1]).__name__ for c in w.log_worker_error.await_args_list]
        print("CACHE",cold,"fired",counts,"errors",errors,"status",status)
        if cold and status!=b"completed":
            assert "NoScriptError" in errors
            await w._load_lua_script()
            assert await w._scan_shard_for_expired_timers(shard, now+4)==1
            assert await r.hget(key,"status")==b"completed"
            print("CACHE manual reload restored delivery")
        assert sum(counts)==1 and status==b"completed"
    finally:
        await r.aclose()
