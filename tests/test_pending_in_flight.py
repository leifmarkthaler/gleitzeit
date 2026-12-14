"""
GPT-41 (M9-13): the own-pending drain must leave messages in flight alone.

A message whose handler is still running stays in the worker's pending list
until it is ACKed. The drain (every OWN_PENDING_INTERVAL) used to re-read the
whole own PEL with XREADGROUP "0" - raising the delivery count of running
messages too - and dead-lettered and ACKed every entry with MAX_DELIVERIES
deliveries without looking at what was running: a handler running longer than
about MAX_DELIVERIES drain intervals lost its pending entry while it ran.

All through the real worker loop (BaseWorker.run) against the stack's Redis,
with short intervals; each test has its own streams.
"""

import asyncio
import os
import uuid

import pytest
import redis.asyncio as aioredis

from gleitzeit.workers.base import BaseWorker, WorkerConfig

REDIS_URL = os.environ["REDIS_URL"]   # set by scripts/test_stack.sh; no default (never a developer's Redis)

GROUP = b"zz-inflight-test-group"
DLQ = b"dead_letter:tasks"

pytestmark = [pytest.mark.asyncio, pytest.mark.redis]


class ScriptedWorker(BaseWorker):
    """Handles messages by their field "kind":
    hold   - waits until released, then succeeds;
    retry  - fails on its first invocation, succeeds afterwards;
    poison - always fails;
    other  - succeeds."""

    def __init__(self, config, bases, interval=0.2, max_deliveries=3, batch=100):
        super().__init__(config)
        self.bases = bases
        self.OWN_PENDING_INTERVAL = interval
        self.RECOVERY_INTERVAL = 60.0          # no dead-consumer scans in these tests
        self.MAX_DELIVERIES = max_deliveries
        self.PENDING_BATCH = batch
        self.release = asyncio.Event()
        self.calls = {}                        # (stream, id) -> invocations
        self.running = set()                   # (stream, id) whose handler runs now
        self.concurrent_twice = []             # (stream, id) invoked while already running
        self.drains = 0

    async def on_initialize(self):
        pass

    def get_base_streams(self):
        return list(self.bases)

    async def drain_own_pending(self, now, skip=frozenset()):
        self.drains += 1
        return await super().drain_own_pending(now, skip=skip)

    async def process_message(self, stream, message_id, data):
        key = (stream, message_id)
        if key in self.running:
            self.concurrent_twice.append(key)
        self.calls[key] = self.calls.get(key, 0) + 1
        self.running.add(key)
        try:
            kind = data.get("kind")
            if kind == "hold":
                await self.release.wait()
                return True
            if kind == "retry":
                return self.calls[key] > 1
            if kind == "poison":
                return False
            return True
        finally:
            self.running.discard(key)


def _stream(base):
    return f"{{shard:0}}:{base}".encode()


@pytest.fixture
async def redis_client():
    client = aioredis.from_url(REDIS_URL)
    made = []
    yield client, made
    for stream in made:
        dead = [i for i, f in await client.xrange(DLQ, min="-", max="+")
                if f.get(b"original_stream") == stream]
        if dead:
            await client.xdel(DLQ, *dead)
        await client.delete(stream)
    await client.aclose()


async def _new_stream(client, made):
    base = f"zz_inflight_test:{uuid.uuid4().hex[:8]}"
    stream = _stream(base)
    await client.xgroup_create(stream, GROUP, id="0", mkstream=True)
    made.append(stream)
    return base, stream


def _worker(bases, worker_id, **kw):
    cfg = WorkerConfig(worker_type="zz_inflight", worker_id=worker_id, consumer_group=GROUP.decode(),
                       redis_url=REDIS_URL, assigned_shards=[0], block_timeout=100, max_concurrent=10)
    return ScriptedWorker(cfg, bases, **kw)


async def _pending(client, stream):
    """{message id: (consumer, times delivered)}"""
    rows = await client.xpending_range(stream, GROUP, min="-", max="+", count=1000)
    return {r["message_id"]: (r["consumer"], r["times_delivered"]) for r in rows}


async def _dead_letters(client, stream, msg_id):
    return [f for _, f in await client.xrange(DLQ, min="-", max="+")
            if f.get(b"original_stream") == stream and f.get(b"message_id") == msg_id]


async def _until(check, timeout=20.0):
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if await check():
            return True
        await asyncio.sleep(0.05)
    return False


async def _start(worker):
    await worker.initialize()
    return asyncio.create_task(worker.run())


async def _stop(worker, task):
    worker.release.set()
    worker._running = False
    await asyncio.wait_for(task, timeout=10)


async def test_a_long_running_handler_keeps_its_pending_entry(redis_client):
    """Held across far more than MAX_DELIVERIES drains: still pending, delivered
    once, not dead-lettered, not ACKed; ACKed normally once it finishes."""
    client, made = redis_client
    base, stream = await _new_stream(client, made)
    worker = _worker([base], "w-hold", interval=0.1, max_deliveries=3)
    task = await _start(worker)
    try:
        msg_id = await client.xadd(stream, {"kind": "hold"})
        key = (stream.decode(), msg_id.decode())
        assert await _until(lambda: _true(key in worker.running))
        start = worker.drains
        assert await _until(lambda: _true(worker.drains >= start + 3 * worker.MAX_DELIVERIES))

        pending = await _pending(client, stream)
        seen = f"pending {pending}, drains {worker.drains - start}, calls {worker.calls}"
        assert pending == {msg_id: (b"w-hold", 1)}, seen
        assert await _dead_letters(client, stream, msg_id) == [], seen
        assert worker.calls == {key: 1}, seen

        worker.release.set()
        assert await _until(lambda: _empty(client, stream))
        assert worker.calls == {key: 1}
        assert worker.concurrent_twice == []
        assert await _dead_letters(client, stream, msg_id) == []
    finally:
        await _stop(worker, task)


async def test_a_poison_message_not_in_flight_is_still_dead_lettered(redis_client):
    """Control: a message really delivered MAX_DELIVERIES times while nothing
    runs it goes to the dead letter queue and is ACKed."""
    client, made = redis_client
    base, stream = await _new_stream(client, made)
    worker = _worker([base], "w-poison", interval=0.1, max_deliveries=3)
    task = await _start(worker)
    try:
        msg_id = await client.xadd(stream, {"kind": "poison"})
        key = (stream.decode(), msg_id.decode())
        assert await _until(lambda: _dead(client, stream, msg_id))
        assert await _until(lambda: _empty(client, stream))
        assert worker.calls[key] == worker.MAX_DELIVERIES
        dead = await _dead_letters(client, stream, msg_id)
        assert len(dead) == 1 and b"Gave up after 3 deliveries" in dead[0][b"error"]
    finally:
        await _stop(worker, task)


async def test_a_mixed_batch(redis_client):
    """A running handler, a retryable message and an exhausted poison message:
    the running one is invoked once and ACKed when it finishes, the retryable
    one re-processed, the poison one dead-lettered."""
    client, made = redis_client
    base, stream = await _new_stream(client, made)
    worker = _worker([base], "w-mixed", interval=0.1, max_deliveries=3)
    task = await _start(worker)
    try:
        hold = await client.xadd(stream, {"kind": "hold"})
        hold_key = (stream.decode(), hold.decode())
        assert await _until(lambda: _true(hold_key in worker.running))
        retry = await client.xadd(stream, {"kind": "retry"})
        poison = await client.xadd(stream, {"kind": "poison"})
        retry_key, poison_key = (stream.decode(), retry.decode()), (stream.decode(), poison.decode())

        assert await _until(lambda: _dead(client, stream, poison))
        assert await _until(lambda: _true(worker.calls.get(retry_key, 0) >= 2))
        start = worker.drains
        assert await _until(lambda: _true(worker.drains >= start + 2 * worker.MAX_DELIVERIES))

        pending = await _pending(client, stream)
        seen = f"pending {pending}, calls {worker.calls}"
        assert pending == {hold: (b"w-mixed", 1)}, seen          # retry and poison are ACKed
        assert await _dead_letters(client, stream, hold) == [], seen
        assert await _dead_letters(client, stream, retry) == [], seen
        assert len(await _dead_letters(client, stream, poison)) == 1, seen
        assert worker.calls[retry_key] == 2, seen
        assert worker.calls[poison_key] == worker.MAX_DELIVERIES, seen

        worker.release.set()
        assert await _until(lambda: _empty(client, stream))
        assert worker.calls[hold_key] == 1
        assert worker.concurrent_twice == []
        assert await _dead_letters(client, stream, hold) == []
    finally:
        await _stop(worker, task)


async def test_the_same_id_on_two_streams(redis_client):
    """In-flight messages are tracked by (stream, id): a message with the same
    id on another stream neither hides the running one nor is skipped itself."""
    client, made = redis_client
    base_a, stream_a = await _new_stream(client, made)
    base_b, stream_b = await _new_stream(client, made)
    worker = _worker([base_a, base_b], "w-twin", interval=0.1, max_deliveries=3)
    task = await _start(worker)
    try:
        same = "1000-1"
        await client.xadd(stream_a, {"kind": "hold"}, id=same)
        key_a = (stream_a.decode(), same)
        assert await _until(lambda: _true(key_a in worker.running))
        await client.xadd(stream_b, {"kind": "retry"}, id=same)
        key_b = (stream_b.decode(), same)

        assert await _until(lambda: _empty(client, stream_b))        # retried while a runs
        start = worker.drains
        assert await _until(lambda: _true(worker.drains >= start + 2 * worker.MAX_DELIVERIES))
        seen = f"calls {worker.calls}, twice {worker.concurrent_twice}"
        assert worker.calls[key_b] == 2, seen
        assert worker.calls[key_a] == 1, seen
        assert await _pending(client, stream_a) == {same.encode(): (b"w-twin", 1)}, seen
        assert await _dead_letters(client, stream_a, same.encode()) == [], seen

        worker.release.set()
        assert await _until(lambda: _empty(client, stream_a))
        assert worker.calls[key_a] == 1
        assert worker.concurrent_twice == []
    finally:
        await _stop(worker, task)


async def test_running_entries_do_not_stop_recovery_of_later_pages(redis_client):
    """More running entries than one page (PENDING_BATCH): the pending entries
    after them are still retried or dead-lettered."""
    client, made = redis_client
    base, stream = await _new_stream(client, made)
    worker = _worker([base], "w-pages", interval=0.1, max_deliveries=3, batch=2)
    task = await _start(worker)
    try:
        holds = [await client.xadd(stream, {"kind": "hold"}) for _ in range(3)]
        hold_keys = [(stream.decode(), h.decode()) for h in holds]
        assert await _until(lambda: _true(all(k in worker.running for k in hold_keys)))
        retry = await client.xadd(stream, {"kind": "retry"})
        poison = await client.xadd(stream, {"kind": "poison"})
        retry_key = (stream.decode(), retry.decode())

        assert await _until(lambda: _dead(client, stream, poison))
        assert await _until(lambda: _true(worker.calls.get(retry_key, 0) >= 2))
        start = worker.drains
        assert await _until(lambda: _true(worker.drains >= start + 2 * worker.MAX_DELIVERIES))
        pending = await _pending(client, stream)
        seen = f"pending {pending}, calls {worker.calls}"
        assert pending == {h: (b"w-pages", 1) for h in holds}, seen
        for h in holds:
            assert await _dead_letters(client, stream, h) == [], seen

        worker.release.set()
        assert await _until(lambda: _empty(client, stream))
        assert all(worker.calls[k] == 1 for k in hold_keys)
        assert worker.concurrent_twice == []
    finally:
        await _stop(worker, task)


async def _true(value):
    return value


async def _empty(client, stream):
    return not await _pending(client, stream)


async def _dead(client, stream, msg_id):
    return bool(await _dead_letters(client, stream, msg_id))
