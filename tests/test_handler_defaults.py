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
        await hd.publish(r, "llm/v1", {"if_unset": {"model": "qwen3"}})
        assert await hd.difference(r, "llm/v1", {}, then) is None
        assert await hd.difference(r, "llm/v1", {}, None) is None                  # recorded before 0.5.8
        await hd.publish(r, "llm/v1", {"if_unset": {"model": "llama3"}})          # gleitzeit.yaml changed
        assert "model" in await hd.difference(r, "llm/v1", {}, then)
        assert await hd.difference(r, "llm/v1", {"model": "qwen3"}, hd.encode({})) is None   # set by the task
    finally:
        await r.flushdb()
        await r.aclose()
