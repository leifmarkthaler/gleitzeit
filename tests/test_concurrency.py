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

from conftest import REDIS_URL, TEST_DB, open_run
from gleitzeit.core.concurrency import PREFIX, CancelledWhileQueued, Slots
from gleitzeit.core.sharding import default_sharding


@pytest_asyncio.fixture
async def redis():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)                      # a running `serve` uses database 0
    await r.flushdb()
    await open_run(r, "wf-slots")                                     # the tasks' run (core/run_guard.py)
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


def a_worker(slots=2):
    """What _WorkerSlot needs of a worker: its slots and the count of tasks waiting outside them."""
    return SimpleNamespace(_semaphore=asyncio.Semaphore(slots), _waiting=0,
                           config=SimpleNamespace(worker_id="task_execution-0@test"))


async def in_a_worker_slot(worker, body):
    """As BaseWorker._process_with_semaphore runs a message: a worker slot, WORKER_SLOT set."""
    from gleitzeit.core.concurrency import WORKER_SLOT
    from gleitzeit.workers.base import _WorkerSlot
    slot = _WorkerSlot(worker)
    await slot.take()
    token = WORKER_SLOT.set(slot)
    try:
        return await body()
    finally:
        WORKER_SLOT.reset(token)
        slot.done()


@pytest.mark.redis
async def test_a_task_waiting_for_an_endpoint_gives_its_worker_slot_back(redis):
    """Found running a Claude benchmark next to one for qwen3.5:4b (max_concurrent 2): the
    Ollama tasks waiting for a slot held all worker slots, the Claude tasks ran one at a time."""
    slots, worker, started = Slots(), a_worker(2), {}
    slots.attach_redis(redis)
    loop = asyncio.get_running_loop()
    t0 = loop.time()

    def model_call(i):
        async def body():
            task = a_task(i)
            await running(redis, task)
            async with slots.slot("ollama-local", 1, task, timeout=60):
                await asyncio.sleep(0.4)
        return body

    async def other_task():
        started["other"] = loop.time() - t0

    calls = [asyncio.create_task(in_a_worker_slot(worker, model_call(i))) for i in range(3)]
    await _until(lambda: worker._waiting == 2)  # one call runs, two wait for the endpoint
    await in_a_worker_slot(worker, other_task)
    assert "other" in started and not all(c.done() for c in calls)   # ran while the model calls wait
    await asyncio.gather(*calls)
    assert worker._waiting == 0 and worker._semaphore._value == 2       # all given back
    assert await redis.zcard(PREFIX + "ollama-local") == 0


async def _until(condition, timeout=10.0):
    """Wait for a state, not a fixed time - fixed sleeps failed under the load of
    the parallel suite (the 0.5.5 release check)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        assert loop.time() < deadline, "the expected state did not come"
        await asyncio.sleep(0.01)


@pytest.mark.redis
async def test_cancelled_while_waiting_outside_its_worker_slot_leaves_the_counts_right(redis):
    slots, worker = Slots(), a_worker(2)
    slots.attach_redis(redis)
    task_a, task_b = a_task("a"), a_task("b")
    await running(redis, task_a)
    await running(redis, task_b)

    holding, release = asyncio.Event(), asyncio.Event()

    async def hold():
        async with slots.slot("ollama-local", 1, task_a, timeout=60):
            holding.set()
            await release.wait()

    async def wait():
        async with slots.slot("ollama-local", 1, task_b, timeout=60):
            pass

    holder = asyncio.create_task(in_a_worker_slot(worker, hold))
    await asyncio.wait_for(holding.wait(), 10)            # a holds the endpoint's one slot
    waiter = asyncio.create_task(in_a_worker_slot(worker, wait))
    await _until(lambda: worker._waiting == 1)            # b waits for it, outside its worker slot
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await holder
    assert worker._waiting == 0 and worker._semaphore._value == 2



@pytest.mark.redis
async def test_a_restarted_worker_frees_the_endpoint_slots_it_held_before(redis):
    """A restart left a local model's two slots taken until their leases ran out (32 min)."""
    from gleitzeit.core.concurrency import release_stale
    slots, worker, other = Slots(), a_worker(2), a_worker(2)
    other.config.worker_id = "task_execution-1@test"
    slots.attach_redis(redis)
    held = []

    async def hold():
        task = a_task("held")
        await running(redis, task)
        async with slots.slot("ollama-local", 2, task, timeout=60):
            held.append(task)
            await asyncio.sleep(30)                      # the worker dies here

    mine = asyncio.create_task(in_a_worker_slot(worker, hold))
    theirs = asyncio.create_task(in_a_worker_slot(other, hold))
    await _until(lambda: len(held) == 2)                  # both hold a slot - not only the first
    assert await redis.zcard(PREFIX + "ollama-local") == 2
    assert await release_stale(redis, "task_execution-0@test") == 1      # only its own
    holders = [h.decode() for h in await redis.zrange(PREFIX + "ollama-local", 0, -1)]
    assert len(holders) == 1 and holders[0].startswith("task_execution-1@test|")
    for t in (mine, theirs):
        t.cancel()
    await asyncio.gather(mine, theirs, return_exceptions=True)
