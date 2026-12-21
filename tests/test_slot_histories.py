"""
Concurrency slots: every history of the slot path.

Two rules on every exit of `Slots.slot` for a task that can be cancelled:
1. the block (the provider call) runs only with a confirmed permission;
2. no holder of this attempt is left in the slot set.

Each test drives one history against the real Redis with a fault wrapper: a Redis call can fail
before it runs ("before"), lose its reply after it ran ("after"), or answer slowly while the
coroutine is cancelled ("slow"). Each asserts the number of block executions and that no holder
of the attempt remains. Written independently by the implementation session (not copied).
"""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import concurrency
from gleitzeit.core.concurrency import PREFIX, Slots
from gleitzeit.core.sharding import default_sharding

KEY = "histories"
OTHER = b"other-holder"
FAR = 10 ** 13                          # a lease far in the future


@pytest_asyncio.fixture
async def redis():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    yield r
    await r.flushdb()
    await r.aclose()


class Faults:
    """The real Redis; `plan` maps (operation, n-th call or None for any) to a fault."""

    def __init__(self, r, plan=None):
        self.r = r
        self.plan = dict(plan or {})
        self.calls = {}
        self.slow_started = asyncio.Event()

    def __getattr__(self, name):
        return getattr(self.r, name)

    def _name(self, op, args):
        if op == "eval":
            script = args[0]
            for label in ("_ACQUIRE", "_QUEUE", "_START"):
                if script == getattr(concurrency, label):
                    return label
            return "eval"
        return op

    async def _call(self, op, args, kwargs):
        name = self._name(op, args)
        n = self.calls[name] = self.calls.get(name, 0) + 1
        fault = self.plan.get((name, n)) or self.plan.get((name, None))
        real = getattr(self.r, op)
        if fault == "slow-before":                # slow before it runs: cancelled meanwhile
            self.plan.pop((name, n), None)
            self.slow_started.set()
            await asyncio.sleep(1.0)
        if fault == "before":
            self.plan.pop((name, n), None)
            raise RedisConnectionError(f"{name} lost before it ran")
        result = await real(*args, **kwargs)
        if fault == "after":
            self.plan.pop((name, n), None)
            raise RedisConnectionError(f"{name} reply lost after it ran")
        if fault == "after-grant" and result == 1:
            self.plan.pop((name, n), None)
            raise RedisConnectionError(f"{name} grant reply lost")
        if fault in ("slow", "slow-grant") and (fault == "slow" or result == 1):
            self.plan.pop((name, n), None)
            self.slow_started.set()
            await asyncio.sleep(30)              # the reply is slow; the test cancels meanwhile
        return result

    async def eval(self, *args, **kwargs):
        return await self._call("eval", args, kwargs)

    async def zrem(self, *args, **kwargs):
        return await self._call("zrem", args, kwargs)

    async def sadd(self, *args, **kwargs):
        return await self._call("sadd", args, kwargs)

    async def hget(self, *args, **kwargs):
        return await self._call("hget", args, kwargs)


def _task(name):
    return SimpleNamespace(id=f"task-{name}", workflow_id="wf-histories")


def _task_key(task):
    return default_sharding.get_task_key(task.id, task.workflow_id)


async def _set_status(r, task, status):
    await r.hset(_task_key(task), "status", status)


async def _holders(r):
    """The holders left in the slot set, besides the other holder a test may have put there."""
    return [h for h in await r.zrange(PREFIX + KEY, 0, -1) if h != OTHER]


async def _run(slots, task, calls):
    async with slots.slot(KEY, 1, task, timeout=60):
        calls.append(1)                          # the provider call


async def _busy_then_free(r, after=0.3):
    await r.zadd(PREFIX + KEY, {OTHER: FAR})

    async def free():
        await asyncio.sleep(after)
        await r.zrem(PREFIX + KEY, OTHER)
    return asyncio.create_task(free())


async def _history(r, task, plan=None, *, busy=False, cancel_at=None, status="running"):
    """Run one attempt. `cancel_at`: when the task is cancelled (status written):
    "before" (before the attempt), "queued" (once marked queued). Returns (calls, error)."""
    await _set_status(r, task, "cancelled" if cancel_at == "before" else status)
    faults = Faults(r, plan)
    slots = Slots()
    slots.attach_redis(faults)
    freeing = await _busy_then_free(r) if busy else None
    calls, error = [], None

    async def cancel_when_queued():
        for _ in range(100):
            if await r.hget(_task_key(task), "status") == b"queued":
                await _set_status(r, task, "cancelled")
                return
            await asyncio.sleep(0.02)
    canceller = asyncio.create_task(cancel_when_queued()) if cancel_at == "queued" else None
    try:
        await _run(slots, task, calls)
    except Exception as e:                       # refusals and undecided slots
        error = e
    if freeing:
        await freeing
    if canceller:
        canceller.cancel()
    return calls, error


# --------------------------------------------------------------------------- the histories

@pytest.mark.redis
async def test_normal(redis):
    calls, error = await _history(redis, _task("normal"))
    assert calls == [1] and error is None and await _holders(redis) == []


@pytest.mark.redis
async def test_free(redis):
    """A free slot, granted at once, the task running: one call."""
    calls, error = await _history(redis, _task("free"))
    assert calls == [1] and await _holders(redis) == []


@pytest.mark.redis
async def test_cancel_free(redis):
    """A free slot granted at once, the task cancelled before admission: no call."""
    calls, error = await _history(redis, _task("cancel-free"), cancel_at="before")
    assert calls == [] and error is not None and await _holders(redis) == []


@pytest.mark.redis
async def test_refused(redis):
    """Busy, queued, cancelled while it waits: refused at the start, no call."""
    calls, error = await _history(redis, _task("refused"), busy=True, cancel_at="queued")
    assert calls == [] and isinstance(error, concurrency.CancelledWhileQueued)
    assert await _holders(redis) == []


@pytest.mark.redis
async def test_refused_before(redis):
    """Busy, cancelled before the queue mark: refused at the mark, no call."""
    calls, error = await _history(redis, _task("refused-before"), busy=True, cancel_at="before")
    assert calls == [] and isinstance(error, concurrency.CancelledWhileQueued)
    assert await _holders(redis) == []


@pytest.mark.redis
async def test_refused_after(redis):
    """Busy, queued, cancelled after the mark; the refused start's slot return loses its reply."""
    calls, error = await _history(redis, _task("refused-after"), {("zrem", 1): "after"},
                                  busy=True, cancel_at="queued")
    assert calls == [] and error is not None and await _holders(redis) == []


@pytest.mark.redis
async def test_grant_lost(redis):
    """Busy; the grant's reply is lost: the permission was never confirmed - no call."""
    calls, error = await _history(redis, _task("grant-lost"), {("_ACQUIRE", None): "after-grant"}, busy=True)
    assert calls == [] and error is not None and await _holders(redis) == []


@pytest.mark.redis
async def test_cancel_grant_lost(redis):
    """Busy, cancelled while queued, and the grant's reply is lost: no call."""
    calls, error = await _history(redis, _task("cancel-grant-lost"), {("_ACQUIRE", None): "after-grant"},
                                  busy=True, cancel_at="queued")
    assert calls == [] and error is not None and await _holders(redis) == []


@pytest.mark.redis
async def test_start_lost(redis):
    """Busy; the start ran but its reply is lost: not confirmed - no call."""
    calls, error = await _history(redis, _task("start-lost"), {("_START", 1): "after"}, busy=True)
    assert calls == [] and error is not None and await _holders(redis) == []


@pytest.mark.redis
async def test_queue_before(redis):
    """Busy; the queue mark is lost before it ran: sent again, then a normal run."""
    calls, error = await _history(redis, _task("queue-before"), {("_QUEUE", 1): "before"}, busy=True)
    assert calls == [1] and error is None and await _holders(redis) == []


@pytest.mark.redis
async def test_queue_after(redis):
    """Busy; the queue mark ran but its reply is lost: it waits, then a normal run."""
    calls, error = await _history(redis, _task("queue-after"), {("_QUEUE", 1): "after"}, busy=True)
    assert calls == [1] and error is None and await _holders(redis) == []


@pytest.mark.redis
async def test_start_before(redis):
    """Busy; the start is lost before it ran: sent again, and only that reply admits the call."""
    calls, error = await _history(redis, _task("start-before"), {("_START", 1): "before"}, busy=True)
    assert calls == [1] and error is None and await _holders(redis) == []


@pytest.mark.redis
async def test_return_before(redis):
    """After a normal call the slot return fails before it took effect: retried, no holder."""
    calls, error = await _history(redis, _task("return-before"), {("zrem", 1): "before"})
    assert calls == [1] and error is None and await _holders(redis) == []


@pytest.mark.redis
async def test_return_after(redis):
    """After a normal call the slot return's reply is lost: no holder, no second call."""
    calls, error = await _history(redis, _task("return-after"), {("zrem", 1): "after"})
    assert calls == [1] and error is None and await _holders(redis) == []


# --------------------------------------------------------------------------- coroutine cancellation

async def _cancelled_while_slow(r, task, plan, busy=False):
    """The worker cancels the coroutine (its cancellation poll) while a reply is slow."""
    await _set_status(r, task, "running")
    faults = Faults(r, plan)
    slots = Slots()
    slots.attach_redis(faults)
    freeing = await _busy_then_free(r, after=0.1) if busy else None
    calls = []
    attempt = asyncio.create_task(_run(slots, task, calls))
    await asyncio.wait_for(faults.slow_started.wait(), 5)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt
    if freeing:
        await freeing
    return calls


@pytest.mark.redis
async def test_cancel_grant_slow(redis):
    """The grant took effect, its reply is slow, the coroutine is cancelled: no call, no holder."""
    calls = await _cancelled_while_slow(redis, _task("cancel-grant-slow"), {("_ACQUIRE", None): "slow-grant"})
    assert calls == [] and await _holders(redis) == []


@pytest.mark.redis
async def test_cancel_index_slow(redis):
    """Granted; the slot-index update is slow and the coroutine is cancelled: no call, no holder."""
    calls = await _cancelled_while_slow(redis, _task("cancel-index-slow"), {("sadd", 1): "slow"})
    assert calls == [] and await _holders(redis) == []


@pytest.mark.redis
async def test_cancel_during_cleanup(redis):
    """The coroutine is cancelled while its slot is being returned (the removal not yet run): the
    return still finishes, the cancellation is passed on, and the block ran exactly once."""
    task = _task("cancel-cleanup")
    await _set_status(redis, task, "running")
    faults = Faults(redis, {("zrem", 1): "slow-before"})
    slots = Slots()
    slots.attach_redis(faults)
    calls = []
    attempt = asyncio.create_task(_run(slots, task, calls))
    await asyncio.wait_for(faults.slow_started.wait(), 5)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt
    assert calls == [1]
    assert await _holders(redis) == []
