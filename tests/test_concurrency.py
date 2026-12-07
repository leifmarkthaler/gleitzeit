"""How many tasks a model endpoint gets at once (core/concurrency.py) - and a
busy endpoint is not a failed one (the circuit breaker does not count timeouts).

Found extracting papers with qwen3.5:4b: 10 requests at once, Ollama took them
one by one, the wait counted against each task's timeout, the timeouts opened
the circuit breaker, a busy model was treated as a failed one."""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core.concurrency import PREFIX, CancelledWhileQueued, Slots
from gleitzeit.core.sharding import default_sharding


@pytest_asyncio.fixture
async def redis():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)                      # a running `serve` uses database 0
    await r.flushdb()
    yield r
    await r.flushdb()
    await r.aclose()


def a_task(i):
    return SimpleNamespace(id=f"task-{i}", workflow_id="wf-slots")


async def running(redis, task):
    """The task as the worker marks it before the handler runs."""
    await redis.hset(default_sharding.get_task_key(task.id, task.workflow_id), mapping={
        "status": "running", "started_at": "2026-01-01T00:00:00"})


@pytest.mark.redis
async def test_at_most_n_at_once_across_processes(redis):
    first, second = Slots(), Slots()                              # two worker processes
    first.attach_redis(redis)
    second.attach_redis(redis)
    now, most = 0, 0

    async def work(slots, i):
        nonlocal now, most
        task = a_task(i)
        await running(redis, task)
        async with slots.slot("ollama-local", 2, task, timeout=60):
            now += 1
            most = max(most, now)
            await asyncio.sleep(0.2)
            now -= 1
    await asyncio.gather(*(work(first if i % 2 else second, i) for i in range(6)))
    assert most == 2
    assert await redis.zcard(PREFIX + "ollama-local") == 0                     # every slot given back


@pytest.mark.redis
async def test_a_waiting_task_is_queued_and_its_time_starts_with_the_slot(redis):
    slots = Slots()
    slots.attach_redis(redis)
    holder, waiter = a_task(1), a_task(2)
    await running(redis, holder)
    await running(redis, waiter)
    waiter_key = default_sharding.get_task_key(waiter.id, waiter.workflow_id)
    seen = []

    async def hold():
        async with slots.slot("busy", 1, holder, timeout=60):
            await asyncio.sleep(0.5)
            seen.append((await redis.hget(waiter_key, "status")).decode())

    async def wait():
        await asyncio.sleep(0.05)
        async with slots.slot("busy", 1, waiter, timeout=60):
            seen.append((await redis.hget(waiter_key, "status")).decode())
    await asyncio.gather(hold(), wait())
    assert seen == ["queued", "running"]
    state = await redis.hgetall(waiter_key)
    assert state[b"started_at"] != b"2026-01-01T00:00:00"                      # the time starts now
    assert float(state[b"queued_s"]) >= 0.3 and b"queued_at" in state


@pytest.mark.redis
async def test_cancelled_while_waiting_runs_nothing_and_frees_the_slot(redis):
    slots = Slots()
    slots.attach_redis(redis)
    holder, waiter = a_task(1), a_task(2)
    await running(redis, waiter)
    ran = []

    async def hold():
        async with slots.slot("busy", 1, holder, timeout=60):
            await asyncio.sleep(0.4)
            await redis.hset(default_sharding.get_task_key(waiter.id, waiter.workflow_id), "status", "cancelled")

    async def wait():
        await asyncio.sleep(0.05)
        with pytest.raises(CancelledWhileQueued):
            async with slots.slot("busy", 1, waiter, timeout=60):
                ran.append(True)
    await asyncio.gather(hold(), wait())
    assert ran == [] and await redis.zcard(PREFIX + "busy") == 0


@pytest.mark.redis
async def test_the_slot_of_a_crashed_worker_frees_itself(redis):
    await redis.zadd(PREFIX + "busy", {"dead-worker": 1})          # a lease that ran out long ago
    slots = Slots()
    slots.attach_redis(redis)
    async with slots.slot("busy", 1, a_task(1), timeout=60):
        assert await redis.zscore(PREFIX + "busy", "dead-worker") is None


async def test_without_redis_the_limit_is_per_process():
    class Broken:
        async def eval(self, *args):
            raise ConnectionError("Redis is down")
    slots = Slots()
    slots.attach_redis(Broken())
    now, most = 0, 0

    async def work():
        nonlocal now, most
        async with slots.slot("k", 2, None):
            now += 1
            most = max(most, now)
            await asyncio.sleep(0.05)
            now -= 1
    await asyncio.gather(*(work() for _ in range(5)))
    assert most == 2


async def test_no_limit_no_waiting():
    slots = Slots()
    async with slots.slot("k", None, None):
        pass


async def test_a_busy_ollama_does_not_open_the_circuit_breaker():
    """Timeouts are slow answers, not a failed service; connection errors still count."""
    import aiohttp
    from gleitzeit.handlers.ollama import OllamaHandler
    handler = OllamaHandler({"circuit_breaker": {"failure_threshold": 3}})

    async def slow():
        raise asyncio.TimeoutError()

    async def down():
        raise aiohttp.ClientConnectionError("refused")
    for _ in range(5):
        with pytest.raises(asyncio.TimeoutError):
            await handler.circuit_breaker.call(slow)
    assert not handler.circuit_breaker.is_open()
    for _ in range(3):
        with pytest.raises(aiohttp.ClientConnectionError):
            await handler.circuit_breaker.call(down)
    assert handler.circuit_breaker.is_open()


async def test_a_slow_openai_endpoint_does_not_open_the_circuit_breaker():
    from gleitzeit.handlers.openai_compatible import EndpointTimeout, OpenAICompatibleHandler
    from gleitzeit.core.errors import ErrorCode
    handler = OpenAICompatibleHandler({"endpoints": {"local": {"base_url": "http://x/v1"}},
                                       "circuit_breaker": {"failure_threshold": 3}})
    breaker = handler._breaker("local")

    async def slow():
        raise EndpointTimeout("no answer", code=ErrorCode.PROVIDER_TIMEOUT)
    for _ in range(5):
        with pytest.raises(EndpointTimeout):
            await breaker.call(slow)
    assert not breaker.is_open()
