"""Handler defaults that decide a result (core/handler_defaults.py, audit 0.5.6 R4)."""

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import handler_defaults as hd
from gleitzeit.handlers.ollama import OllamaHandler
from gleitzeit.handlers.python import PythonHandler


def test_what_applies_is_what_the_task_does_not_set():
    spec = OllamaHandler({"default_model": "qwen3", "default_options": {"temperature": 0.2}}).replay_defaults()
    assert hd.applied(spec, {"prompt": "x"}) == {"model": "qwen3", "options": {"temperature": 0.2}}
    assert hd.applied(spec, {"prompt": "x", "model": "llama3"}) == {"options": {"temperature": 0.2}}
    assert hd.applied(spec, {"model": "m", "options": {}}) == {}
    assert hd.applied(PythonHandler({}).replay_defaults(), {"code": "1"}) == {"mode": "subprocess"}
    container = PythonHandler({"execution": {"mode": "container", "container": {"image": "img:1"}}})
    assert hd.applied(container.replay_defaults(), {}) == {"mode": "container", "image": "img:1"}
    assert hd.applied(None, {"a": 1}) == {}


@pytest.mark.redis
async def test_a_changed_default_is_a_difference():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    try:
        then = hd.encode({"model": "qwen3"})
        assert await hd.difference(r, "llm/v1", {}, then) == "its handler's current defaults are not known"
        await hd.publish(r, "llm/v1", {"if_unset": {"model": "qwen3"}}, worker_id="")
        assert await hd.difference(r, "llm/v1", {}, then) is None
        assert await hd.difference(r, "llm/v1", {}, None) is None                  # recorded before 0.5.8
        await hd.publish(r, "llm/v1", {"if_unset": {"model": "llama3"}}, worker_id="")          # gleitzeit.yaml changed
        assert "model" in await hd.difference(r, "llm/v1", {}, then)
        assert await hd.difference(r, "llm/v1", {"model": "qwen3"}, hd.encode({})) is None   # set by the task
    finally:
        await r.flushdb()
        await r.aclose()


@pytest.mark.redis
async def test_workers_with_different_defaults_for_one_protocol_allow_no_reuse():
    """R02 (adversarial audit): defaults were published per protocol - the
    worker started last overwrote the others. A task recorded on worker A
    (model a) was reused because A had published last, though a rerun could go
    to worker B (model b). With live workers disagreeing, nothing is reused."""
    from gleitzeit.core import worker_registry as wr
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    try:
        for wid in ("task_execution-0@a", "task_execution-1@b"):
            await wr.register(r, "task_execution", wid, {"worker_id": wid, "worker_type": "task_execution"})
        await hd.publish(r, "llm/v1", {"if_unset": {"model": "b"}}, worker_id="task_execution-1@b")
        await hd.publish(r, "llm/v1", {"if_unset": {"model": "a"}}, worker_id="task_execution-0@a")
        why = await hd.difference(r, "llm/v1", {}, hd.encode({"model": "a"}))
        assert why and "differ" in why
        await wr.unregister(r, "task_execution", "task_execution-1@b")           # B is gone: A decides
        assert await hd.difference(r, "llm/v1", {}, hd.encode({"model": "a"})) is None
    finally:
        await r.flushdb()
        await r.aclose()


def test_an_empty_endpoint_records_the_default_it_gets():
    """R03 (adversarial audit): `endpoint: null` or "" sends an OpenAI-compatible
    task to the default endpoint (`params.get('endpoint') or default`) - the
    record said no default applied, so a changed default endpoint was reused."""
    from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler
    h = OpenAICompatibleHandler({"endpoints": {"a": {"base_url": "http://a"}, "b": {"base_url": "http://b"}},
                                 "default": "a"})
    spec = h.replay_defaults()
    for params in ({}, {"endpoint": None}, {"endpoint": ""}):
        assert hd.applied(spec, params) == {"endpoint": ["a", "http://a"]}, params
    assert hd.applied(spec, {"endpoint": "b"}) == {}
