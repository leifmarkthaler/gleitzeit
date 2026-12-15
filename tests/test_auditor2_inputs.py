"""Cross-component tests. Run only inside scripts/test_stack.sh."""
import os
import asyncio
import json
from types import SimpleNamespace
import pytest
import redis.asyncio as redis
if not (os.environ.get("GLEITZEIT_REQUIRE_TEST_REDIS") == "1" or os.environ.get("TEST_STACK_ID")) or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run in designated stack only")

from conftest import API_URL, TEST_DB, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import run_index, run_result, blobs, fingerprint
from gleitzeit.core.sharding import default_sharding as sh
from test_e2e import finish, py
from test_run_index import live


async def submit(c, jobs, **opts):
    wf = (await c.submit_workflow({"name":"audit-input","tasks":jobs, **opts})).workflow_id
    status, tasks = await finish(c,wf)
    assert status == "completed", (status,list(tasks))
    return wf, tasks


@pytest.mark.api
@pytest.mark.parametrize("field", ["id","$blob"])
async def test_replay_changed_document(field):
    def make(n):
        document = {field:"sample", "revision":n}
        assert not blobs.is_ref(document)
        return [py("doc","result = "+repr(document)),
                py("analysis","result = inputs['doc']['revision'] * 2", deps=["doc"])]
    async with GleitzeitClient(API_URL) as c:
        src, a = await submit(c, make(1))
        p = await c.replay_workflow(src,workflow={"name":"audit-input", "tasks":make(2)})
        st, b = await finish(c,p["workflow_id"])
        _, fresh = await submit(c, make(2))
        print("replay",field,"rerun",p["rerun"],"check",p["check"],"revision",
              b["doc"]["result"]["revision"],"original,replayed,fresh",
              a["analysis"]["result"],b["analysis"]["result"],fresh["analysis"]["result"])
        assert st=="completed" and b["doc"]["result"]["revision"]==2
        assert a["analysis"]["result"]==2 and fresh["analysis"]["result"]==4
        assert b["analysis"]["result"] == fresh["analysis"]["result"], "stale output after input changed"


@pytest.mark.api
async def test_remove_task_only():
    async with GleitzeitClient(API_URL) as c:
        survivor = py("keep","result = 42")
        wf, _ = await submit(c,[survivor,py("remove","result = 2")])
        p = await c.replay_workflow(wf,workflow={"name":"audit-input","tasks":[survivor]})
        st, b = await finish(c,p["workflow_id"])
        print("removal","rerun",p["rerun"], "decision",b["keep"].get("replay_decision"))
        assert st=="completed" and set(b)=={"keep"}
        assert "keep" not in p["rerun"], "deleting an unrelated task reran retained work"


@pytest.mark.api
@pytest.mark.parametrize("property", ["result", "time"])
async def test_sdk_fields(property):
    async with GleitzeitClient(API_URL) as c:
        wf, tasks = await submit(c,[py("job","result = {'value':42}")])
        task_id = tasks["job"]["task_id"]
        raw = await c.get_task(task_id)
        job = await c.get_task_status(task_id)
        run = await c.get_workflow_status(wf)
        server = await c._request("GET", f"/workflows/{wf}")
        print("fields",property,"server/task",raw["state"].get("result"),"client",job.result,
              "server/time",bool(server["state"].get("completed_at")),"client",bool(run.completed_at))
        if property == "result":
            assert raw["state"]["result"]=={"value":42}
            assert job.result==raw["state"]["result"], "SDK lost the inline result"
        else:
            assert server["state"].get("completed_at"), "server did not record completion time"
            assert run.completed_at==server["state"]["completed_at"], "SDK lost completion time"


@pytest.mark.parametrize("scope",["task","workflow"])
@pytest.mark.parametrize("late",[False,True])
async def test_wait_deadline(scope,late):
    c = GleitzeitClient(API_URL)
    async def poll(*args,**kwargs):
        if late:
            await asyncio.sleep(.15)
        return SimpleNamespace(status="completed")
    setattr(c,"get_"+scope+"_status",poll)
    call = getattr(c,"wait_for_"+scope)
    if late:
        with pytest.raises(TimeoutError):
            await call("synthetic",timeout=.03,poll_interval=.01)
    else:
        assert (await call("synthetic",timeout=1)).status == "completed"


@pytest.mark.parametrize("nested,missing",[(True,False),(False,True),(True,True)])
async def test_result_missing_path(nested,missing):
    value = {"measurement":42}
    spec = {"x":"${job.unknown}" if missing else "${job.measurement}"}
    if nested:
        spec = {"experiment":spec}
    assert not run_result.problems(spec,["job"])
    async def load(v):
        return v
    result = await run_result.evaluate(spec,{"job":{"status":"completed","result":value}},load)
    assert result["available"] is not missing
    if missing:
        assert result["missing"]


@pytest.mark.api
async def test_nested_report_contract():
    async with GleitzeitClient(API_URL) as c:
        wf, _ = await submit(c,[py("job","result = {'measurement':42}")],
                             result={"experiment":{"x":"${job.unknown}"}})
        c.retry_config["max_retries"]=1
        report = await c.get_workflow_report(wf)
        assert not report["result"]["available"]


@pytest.mark.redis
async def test_file_more_on_boundary():
    r = redis.from_url(REDIS_URL,db=TEST_DB)
    try:
        assert not await run_index._newest(r,10)
        for i in [1,2]:
            wf = await live(r,i)
            await r.hset(sh.get_task_key(wf+"-t",wf),"files",json.dumps([{"name":"doc.txt","size":1,"sha256":"a"*64}]))
        a, more = await run_index.list_files(r,limit=1)
        b, end = await run_index.list_files(r,limit=1,offset=1)
        print("file pages",len(a),more,len(b),end)
        assert len(a)==len(b)==1 and a[0]["workflow_id"]!=b[0]["workflow_id"] and not end
        assert more, "page two has a file while page one advertises no more"
    finally:
        await r.aclose()
