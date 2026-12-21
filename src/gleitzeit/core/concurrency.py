"""
How many tasks a model endpoint gets at once - across all workers and machines.

A local model (Ollama on a laptop) works through requests one by one; the rest
wait in its queue - and that wait counted against each task's timeout: tasks
timed out while the model was busy, the circuit breaker took the busy model
for a failed one (found extracting papers with qwen3.5:4b, 10 at once).

With `max_concurrent: N` on a handler / endpoint, a task waits in Gleitzeit
instead, with status `queued`, until one of N slots is free; then it is
`running` and its time starts (`started_at`, its timeout, the duration the UI
shows). The slots are held in Redis - a sorted set of holders, each with a
lease (the task's timeout plus a margin) so a crashed worker's slot frees
itself - and taken atomically on Redis's clock. Without Redis: per process.

While it waits, a task gives its worker slot back (WORKER_SLOT): the worker
runs other tasks meanwhile - a run's Python, shell or cloud-model tasks are
not held up behind a queue for a local model (found running a Claude
benchmark next to one for qwen3.5:4b with max_concurrent 2: the waiting
Ollama tasks held all ten worker slots).
"""

import asyncio
import contextlib
import contextvars
import logging
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

# The worker slot the current task holds (workers/base.py): released while the task
# waits for an endpoint slot, taken again before it runs. None outside a worker.
WORKER_SLOT: contextvars.ContextVar = contextvars.ContextVar("gleitzeit_worker_slot", default=None)

from .sharding import default_sharding

logger = logging.getLogger(__name__)

PREFIX = "gleitzeit:slots:"
INDEX = PREFIX + "index"          # the slot sets in use - for release_stale()
LEASE_MARGIN_S = 120

# KEYS[1] the slot set; ARGV: limit, lease (ms), holder. 1 if taken, else 0.
_ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[1]) then
    redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
    redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]) + 60000)
    return 1
end
return 0
"""

# The task waits for a slot: `queued` - only if it is still running, in one step, so a cancel
# accepted before the mark is not overwritten. 1 if marked, else 0.
_QUEUE = """
if redis.call('HGET', KEYS[1], 'status') ~= 'running' then return 0 end
redis.call('HSET', KEYS[1], 'status', 'queued', 'queued_at', ARGV[1])
return 1
"""

# The task is running now - unless it was cancelled while it waited.
_START = """
if redis.call('HGET', KEYS[1], 'status') ~= 'queued' then return 0 end
redis.call('HSET', KEYS[1], 'status', 'running', 'started_at', ARGV[1], 'queued_s', ARGV[2])
return 1
"""


class Slots:
    """Slots per key, shared through Redis once attached (`attach_redis`)."""

    def __init__(self):
        self._redis = None
        self._local: Dict[str, asyncio.Semaphore] = {}
        self._failed = False

    def attach_redis(self, redis) -> None:
        self._redis = redis

    @contextlib.asynccontextmanager
    async def slot(self, key: str, limit: Optional[int], task: Any = None, timeout: float = 300):
        """Hold one of `limit` slots of `key` while the block runs (no limit: none)."""
        if not limit:
            yield
            return
        if self._redis is not None:
            # "<worker id>|<random>": a restarted worker frees what it held before (release_stale)
            worker_slot = WORKER_SLOT.get()
            holder = f"{getattr(worker_slot, 'owner', None) or '-'}|{uuid.uuid4().hex}"
            try:
                await self._acquire(key, int(limit), holder, task, timeout)
            except BaseException as e:
                # Whatever went wrong - a refusal, a lost or slow reply, the coroutine cancelled
                # while it waited for one - this attempt may hold the slot: give it back first
                # Then: never a local fallback for an uncertain decision.
                await self._cleanup(key, holder)
                if not isinstance(e, Exception) or isinstance(e, (CancelledWhileQueued, SlotDecisionUnknown)):
                    raise
                if _task_key(task) is not None:
                    # A task that can be cancelled runs only with a confirmed shared decision: a
                    # failed or lost reply anywhere on the slot path is no permission.
                    raise SlotDecisionUnknown(f"the slot decision is unknown: {e}") from e
                # Redis unreachable for work no one can cancel: limit this process
                if not self._failed:
                    logger.warning(f"Shared concurrency limit unavailable ({e}) - limiting per process")
                    self._failed = True
            else:
                try:
                    yield
                finally:
                    await self._cleanup(key, holder)      # every exit, the normal one included
                return
        semaphore = self._local.setdefault(key, asyncio.Semaphore(int(limit)))
        async with semaphore:
            yield

    async def _acquire(self, key: str, limit: int, holder: str, task: Any, timeout: float) -> None:
        lease_ms = int((float(timeout or 300) + LEASE_MARGIN_S) * 1000)
        task_key = _task_key(task)
        waited, delay, queued = 0.0, 0.1, False
        worker_slot, gave_back = WORKER_SLOT.get(), False
        while not await self._redis.eval(_ACQUIRE, 1, PREFIX + key, limit, lease_ms, holder):
            if not queued and task_key:
                if not await self._decision(_QUEUE, task_key, datetime.utcnow().isoformat()):
                    # no longer running - cancelled before it began to wait: do not wait, do not run
                    raise CancelledWhileQueued("the task was cancelled before it began to wait for a free slot")
                queued = True
            if worker_slot is not None and not gave_back:
                worker_slot.wait_outside()              # the worker runs other tasks meanwhile
                gave_back = True
            await asyncio.sleep(delay)
            waited += delay
            delay = min(delay * 1.5, 1.0)
        with contextlib.suppress(Exception):
            await self._redis.sadd(INDEX, PREFIX + key)
        if gave_back:
            await worker_slot.take()                    # a worker slot again before it runs
        # Every grant needs the task's permission, the immediate one too; on any
        # exception below Slots.slot gives the slot back.
        if queued and task_key:
            started = await self._decision(_START, task_key, datetime.utcnow().isoformat(), f"{waited:.1f}")
            if not started:                 # cancelled while it waited: do not run
                raise CancelledWhileQueued("the task was cancelled while it waited for a free slot")
        elif task_key:
            try:
                status = await self._redis.hget(task_key, b"status")
            except Exception as lost:
                raise SlotDecisionUnknown(f"the admission could not be confirmed: {lost}") from lost
            # a task with no record at all is untracked work, which nothing can cancel
            if status is not None and status != b"running":
                raise CancelledWhileQueued("the task was cancelled before it was admitted to a free slot")

    async def _cleanup(self, key: str, holder: str) -> None:
        """Give the slot back on every exit, protected against cancellation: a coroutine cancelled
        meanwhile (the worker's cancellation poll) waits for the removal to finish, then the
        cancellation is passed on. Runs no part of the guarded block again."""
        removal = asyncio.ensure_future(self._give_back(key, holder))
        cancelled = False
        while not removal.done():
            try:
                await asyncio.shield(removal)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError()

    async def _give_back(self, key: str, holder: str) -> None:
        """Remove this holder from the slot set - idempotent, so it is repeated until a reply
        confirms it (a lost reply to a removal that took effect is harmless). If Redis cannot be
        reached at all the holder's lease ends it (the task's timeout plus LEASE_MARGIN_S)."""
        delay = 0.05
        for _ in range(5):
            try:
                await self._redis.zrem(PREFIX + key, holder)
                return
            except Exception:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)

    async def _decision(self, script: str, task_key: bytes, *args) -> int:
        """Run _QUEUE or _START; only a reply that arrived is permission.

        When the reply is lost, the task's status tells what happened. The step did not run
        (status unchanged): it is sent again, and only that new reply can give permission. The
        task is no longer runnable - cancelled: 0. _QUEUE took effect: 1 - the task only waits.
        _START took effect, or nothing can be read: SlotDecisionUnknown - the permission was
        never confirmed, so the task does not run."""
        effect, before = (b"queued", b"running") if script == _QUEUE else (b"running", b"queued")
        for _ in range(3):
            try:
                return await self._redis.eval(script, 1, task_key, *args)
            except Exception as lost:
                try:
                    status = await self._redis.hget(task_key, b"status")
                except Exception:
                    raise SlotDecisionUnknown(f"the slot decision is unknown: {lost}") from lost
                if status == before:
                    continue                    # provably not run: send it again
                if status == effect and script == _QUEUE:
                    return 1                    # it waits now - no permission to run is implied
                if status == effect:
                    raise SlotDecisionUnknown(f"the start was recorded but its reply was lost: {lost}") from lost
                return 0                        # cancelled (or otherwise no longer waiting)
        raise SlotDecisionUnknown("the slot decision is unknown after three attempts")


async def release_stale(redis, worker_id: str) -> int:
    """Free the endpoint slots this worker held before it (re)started - none of its tasks
    runs any more. Without this a restart left them taken until their lease ran out
    (the task's timeout plus two minutes): a local model's two slots blocked for half
    an hour while nothing ran. Returns how many were freed."""
    freed = 0
    for key in await redis.smembers(INDEX):
        key = key.decode() if isinstance(key, bytes) else key
        mine = [h for h in await redis.zrange(key, 0, -1)
                if (h.decode() if isinstance(h, bytes) else h).startswith(f"{worker_id}|")]
        if mine:
            freed += await redis.zrem(key, *mine)
    return freed


class SlotDecisionUnknown(RuntimeError):
    """The queue or start decision for a task could not be read (its reply was lost and the
    status could not be read back): the task does not run, and the slot is given back."""


class CancelledWhileQueued(RuntimeError):
    """Not run: cancelled while waiting (the worker records it as cancelled)."""


def _task_key(task: Any) -> Optional[bytes]:
    task_id, workflow_id = getattr(task, "id", None), getattr(task, "workflow_id", None)
    if not task_id or not workflow_id:
        return None
    return default_sharding.get_task_key(task_id, workflow_id).encode()
