"""Auditor 2. Disposable Docker stack only. No live model services."""
import os
import json
import pytest
import redis.asyncio as redis
from aiohttp import web
from conftest import REDIS_URL, TEST_DB

if not os.environ.get("REDIS_URL") or not (os.environ.get("TEST_STACK_ID") or os.getenv("GLEITZEIT_REQUIRE_TEST_REDIS") == "1"):
    raise RuntimeError("Run through scripts/test_stack.sh")
from gleitzeit.core import handler_defaults as hd
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers import handler_loader
from gleitzeit.handlers.registry import HandlerRegistry
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
from gleitzeit.workers.task_execution_worker import TaskExecutionWorker


def config(kind, types=None):
    return WorkerConfig(worker_type=kind, worker_id=kind+"-1@audit", consumer_group="audit",
                        redis_url=REDIS_URL, enabled_task_types=types)


@pytest.mark.redis
async def test_matrix():
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    loader = WorkflowLoaderWorkerV2(config("workflow_loader"))
    worker = TaskExecutionWorker(config("task_execution"))
    worker.redis = r
    caps = handler_loader.get_all_capabilities()
    try:
        await worker._register_handlers()
        assert set(worker.handlers) == set(caps) == set(loader.supported_methods)
        for proto, c in sorted(caps.items()):
            h = worker.handlers[proto]
            k = f"handler:registry:{h.handler_id}"
            assert await r.exists(k) and await r.ttl(k)>0
            assert HandlerRegistry.get_handler(proto) is type(h)
            for m in c.get("methods", {}):
                assert m in loader.supported_methods[proto]
                assert HandlerRegistry.get_handler_for_method(m) is type(h)
            print("CAP", json.dumps([proto, type(h).__name__, c["task_types"],
                list(c["methods"]), bool(h.replay_defaults()), hasattr(h,"attach_redis")]))
    finally:
        await r.aclose()


def test_alias_agreement():
    loader = WorkflowLoaderWorkerV2(config("workflow_loader"))
    bad = []
    for alias, proto in sorted(loader.type_to_protocol.items()):
        h = HandlerRegistry.get_handler_for_type(alias)
        selected = TaskExecutionWorker(config("task_execution", [alias]))
        if h is not HandlerRegistry.get_handler(proto) or proto not in selected.handlers:
            bad.append([alias, proto, h.get_capabilities()["protocol"], sorted(selected.handlers)])
    print("ALIASES", len(loader.type_to_protocol), "conflicts", bad)
    assert not bad


@pytest.mark.redis
@pytest.mark.parametrize("kind", ["vllm-base", "vllm-explicit", "openai-explicit", "openai-default"])
async def test_changed_request(kind):
    calls = []
    async def echo(req):
        body = await req.json()
        calls.append((req.path, body.get("temperature"), body.get("max_tokens")))
        text = f'{req.path}:{body.get("temperature")}:{body.get("max_tokens")}'
        return web.json_response({"id":"fixture","model":"tiny",
            "choices":[{"text":text, "message":{"role":"assistant","content":text},"finish_reason":"stop"}]})
    app = web.Application()
    app.router.add_post("/{path:.*}",echo)
    runner = web.AppRunner(app)
    await runner.setup()
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    try:
        site = web.TCPSite(runner,"127.0.0.1",0)
        await site.start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        params = {"model":"tiny", "prompt":"one"}
        if kind.startswith("vllm"):
            proto, meth = "vllm/v1","vllm/completions"
            if kind == "vllm-explicit":
                params.update(temperature=.4,max_tokens=5)
            cfgs = [{"base_url":url,"default_model":"tiny","default_temperature":t,"default_max_tokens":n}
                    for t,n in [(.2,12),(.9,37)]]
        else:
            proto, meth = "openai/v1","openai/chat"
            if kind == "openai-explicit":
                params["endpoint"]="local"
            cfgs = [{"endpoints":{"local":{"base_url":url+path}}} for path in ["/one","/two"]]
        handler_loader.get_all_capabilities()
        cls = HandlerRegistry.get_handler(proto)
        handlers = [cls(cfg) for cfg in cfgs]
        old = hd.encode(hd.applied(handlers[0].replay_defaults(),params))
        await hd.publish(r,proto,handlers[1].replay_defaults())
        reason = await hd.difference(r,proto,params,old)
        results = []
        for h in handlers:
            result = await h.execute(Task(name="ask",protocol=proto,method=meth,params=dict(params)))
            assert result.status == TaskStatus.COMPLETED, result.error
            results.append(result.result["response"])
        assert len(calls) == 2 and (calls[0] != calls[1]) == (results[0] != results[1])
        print("DEFAULTS",kind,calls,"different answer",results[0]!=results[1],"reuse refused",bool(reason))
        assert bool(reason) == (calls[0]!=calls[1])
    finally:
        await r.aclose()
        await runner.cleanup()
