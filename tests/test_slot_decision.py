"""
M91-14 (GPT-126): a lost Redis reply to the queue or start decision never becomes permission to
run. The decision is read back from the task's status; a step whose reply was lost before it ran
is tried again; when the decision cannot be read the task does not run, there is no local
fallback, and the slot is given back.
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

    def __init__(self, r, before=(), unreadable=False):
        self.r, self.before, self.unreadable = r, set(before), unreadable

    def __getattr__(self, name):
        return getattr(self.r, name)

    async def eval(self, script, *args):
        if script in self.before:                 # the request is lost before the script runs
            self.before.discard(script)
            raise RedisConnectionError("lost before it ran")
        return await self.r.eval(script, *args)

    async def hmget(self, *args):
        if self.unreadable:
            raise RedisConnectionError("cannot read the decision back")
        return await self.r.hmget(*args)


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
