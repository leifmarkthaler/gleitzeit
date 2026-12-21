"""Timers after Redis has lost its cached scripts.

A restart, a failover or SCRIPT FLUSH empties Redis's script cache. A due timer is then still
fired: the TimerWorker sends the script itself when its cached copy is gone, instead of failing
every timer on every scan. With the script cached, a timer fires by the script's digest alone.
"""

import asyncio

from redis import exceptions as redis_exceptions

from gleitzeit.workers.timer_worker import TimerWorker

TIMER = [b"workflow_id", b"wf", b"task_id", b"t", b"timer_type", b"sleep", b"wake_time", b"1"]


class _ScriptCacheRedis:
    """Redis answering for one timer: with its script cached, or as after the cache was lost."""

    def __init__(self, lose_script: bool):
        self.lose_script = lose_script
        self.evalsha_calls = self.eval_calls = 0

    async def evalsha(self, sha, *args):
        self.evalsha_calls += 1
        if self.lose_script:
            raise redis_exceptions.NoScriptError("NOSCRIPT No matching script.")
        return TIMER

    async def eval(self, script, *args):
        self.eval_calls += 1
        return TIMER


def _timer_worker(redis):
    worker = TimerWorker.__new__(TimerWorker)          # one firing needs no running worker
    worker.redis, worker.lua_script, worker.lua_script_sha = redis, "return 1", "0" * 40
    fired, errors = [], []

    async def fire(metadata):
        fired.append(metadata)

    async def log_worker_error(*args, **kwargs):
        errors.append(args)

    worker._fire_timer, worker.log_worker_error = fire, log_worker_error
    return worker, fired, errors


def test_a_due_timer_fires_after_redis_lost_its_script():
    redis = _ScriptCacheRedis(lose_script=True)
    worker, fired, errors = _timer_worker(redis)
    metadata = asyncio.run(worker._try_fire_timer(b"timer:key", 2.0, b"index"))
    assert metadata and len(fired) == 1, "a due timer did not fire after the script cache was lost"
    assert (redis.evalsha_calls, redis.eval_calls) == (1, 1)
    assert errors == []


def test_with_the_script_cached_a_timer_fires_by_its_digest_alone():
    redis = _ScriptCacheRedis(lose_script=False)
    worker, fired, _ = _timer_worker(redis)
    assert asyncio.run(worker._try_fire_timer(b"timer:key", 2.0, b"index"))
    assert (redis.evalsha_calls, redis.eval_calls) == (1, 0)
    assert len(fired) == 1
