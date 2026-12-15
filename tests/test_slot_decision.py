"""
M91-14 / M91-2 (GPT-126, GPT-130): a lost Redis reply on the slot path never becomes permission to
run. A step provably lost before it ran is sent again, and only that new reply can give permission;
a start that took effect without its reply arriving, a lost grant or an unreadable decision runs
nothing, with no local fallback, and the slot is given back.
"""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import concurrency
from gleitzeit.core.concurrency import PREFIX, SlotDecisionUnknown, Slots
from gleitzeit.core.sharding import default_sharding


@pytest_asyncio.fixture
async def redis():
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    yield r
    await r.flushdb()
    await r.aclose()


class Faulty:
    """The real Redis, except for the faults a test asks for."""

    def __init__(self, r, before=(), after=(), unreadable=False):
        self.r, self.before, self.after, self.unreadable = r, set(before), set(after), unreadable

    def __getattr__(self, name):
        return getattr(self.r, name)

    async def eval(self, script, *args):
        if script in self.before:                 # the request is lost before the script runs
            self.before.discard(script)
            raise RedisConnectionError("lost before it ran")
        result = await self.r.eval(script, *args)
        if script in self.after:                  # the script ran, its reply is lost
            self.after.discard(script)
            raise RedisConnectionError("reply lost after it ran")
        return result

    async def hget(self, *args):
        if self.unreadable:
            raise RedisConnectionError("cannot read the decision back")
        return await self.r.hget(*args)


async def _waiting_task(r, task, holder_key="busy"):
    await r.hset(default_sharding.get_task_key(task.id, task.workflow_id), mapping={"status": "running"})
    await r.zadd(PREFIX + holder_key, {"someone-else": 10 ** 13})             # the only slot is taken


@pytest.mark.redis
@pytest.mark.parametrize("step", ["queue", "start"])
async def test_a_step_lost_before_it_ran_is_tried_again_and_the_task_runs(redis, step):
    task = SimpleNamespace(id="t-1", workflow_id="wf-decision")
    await _waiting_task(redis, task)
    script = concurrency._QUEUE if step == "queue" else concurrency._START
    slots = Slots()
    slots.attach_redis(Faulty(redis, before=[script]))
    ran = []

    async def free_the_slot():
        await asyncio.sleep(0.3)
        await redis.zrem(PREFIX + "busy", "someone-else")
    asyncio.create_task(free_the_slot())
    async with slots.slot("busy", 1, task, timeout=60):
        ran.append(True)
    assert ran == [True]
    assert await redis.hget(default_sharding.get_task_key(task.id, task.workflow_id), "status") == b"running"
    assert await redis.zcard(PREFIX + "busy") == 0


@pytest.mark.redis
async def test_an_unreadable_decision_runs_nothing_and_frees_the_slot(redis):
    task = SimpleNamespace(id="t-2", workflow_id="wf-decision")
    await _waiting_task(redis, task)
    slots = Slots()
    slots.attach_redis(Faulty(redis, before=[concurrency._START], unreadable=True))
    ran = []

    async def free_the_slot():
        await asyncio.sleep(0.3)
        await redis.zrem(PREFIX + "busy", "someone-else")
    asyncio.create_task(free_the_slot())
    with pytest.raises(SlotDecisionUnknown):
        async with slots.slot("busy", 1, task, timeout=60):
            ran.append(True)
    assert ran == []                                     # no local-semaphore fallback
    assert await redis.zcard(PREFIX + "busy") == 0       # the slot it had taken is given back


async def _undecided(redis, task, faulty):
    await _waiting_task(redis, task)
    slots = Slots()
    slots.attach_redis(faulty)
    ran = []

    async def free_the_slot():
        await asyncio.sleep(0.3)
        await redis.zrem(PREFIX + "busy", "someone-else")
    asyncio.create_task(free_the_slot())
    with pytest.raises(SlotDecisionUnknown):
        async with slots.slot("busy", 1, task, timeout=60):
            ran.append(True)
    assert ran == []
    # no holder of this task is left (only the other holder, until it frees its slot)
    assert set(await redis.zrange(PREFIX + "busy", 0, -1)) <= {b"someone-else"}


@pytest.mark.redis
async def test_a_start_recorded_without_its_reply_runs_nothing(redis):
    task = SimpleNamespace(id="t-3", workflow_id="wf-decision")
    await _undecided(redis, task, Faulty(redis, after=[concurrency._START]))


@pytest.mark.redis
async def test_a_grant_whose_reply_was_lost_runs_nothing_and_frees_the_slot(redis):
    task = SimpleNamespace(id="t-4", workflow_id="wf-decision")
    faulty = Faulty(redis)

    async def eval_(script, *args):                 # lose only the reply of the successful grant
        result = await redis.eval(script, *args)
        if script == concurrency._ACQUIRE and result == 1:
            raise RedisConnectionError("lost grant reply")
        return result
    faulty.eval = eval_
    await _undecided(redis, task, faulty)
    assert await redis.zcard(PREFIX + "busy") == 0   # the granted slot was given back


@pytest.mark.redis
async def test_work_no_one_can_cancel_still_falls_back_when_redis_is_unreachable(redis):
    slots = Slots()
    slots.attach_redis(Faulty(redis, before=[concurrency._ACQUIRE]))
    ran = []
    async with slots.slot("busy", 1, None, timeout=60):
        ran.append(True)
    assert ran == [True]
