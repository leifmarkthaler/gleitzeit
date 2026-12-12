"""
Pending message recovery against a real Redis (see workers/pending_recovery.py).

Each test uses its own uniquely named stream, so it can run next to a live
Gleitzeit instance on the same Redis without touching its data.
"""

import asyncio
import uuid

import pytest
import redis.asyncio as aioredis

from gleitzeit.workers.base import BaseWorker, WorkerConfig
from conftest import TEST_REDIS_URL

REDIS_URL = TEST_REDIS_URL       # the test database, not the server's (was database 0)
GROUP = b"zz-recovery-test-group"


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.redis,
]


class RecordingWorker(BaseWorker):
    """Worker on a private test stream that records what it processes."""

    def __init__(self, config, stream_base, result=True):
        super().__init__(config)
        self.stream_base = stream_base
        self.result = result
        self.processed = []
        # fast timings for tests
        self.OWN_PENDING_INTERVAL = 0.2
        self.RECOVERY_INTERVAL = 0.2
        self.CLAIM_MIN_IDLE_MS = 100
        self.MAX_DELIVERIES = 3

    async def on_initialize(self):
        pass

    def get_base_streams(self):
        return [self.stream_base]

    async def process_message(self, stream, message_id, data):
        self.processed.append((message_id, data.get("n")))
        return self.result


@pytest.fixture
async def env():
    """A unique stream (on shard 0) with its consumer group, cleaned up afterwards."""
    base = f"zz_recovery_test:{uuid.uuid4().hex[:8]}"
    stream = f"{{shard:0}}:{base}".encode()
    client = aioredis.from_url(REDIS_URL)
    await client.xgroup_create(stream, GROUP, id="0", mkstream=True)
    extra_keys = []
    yield base, stream, client, extra_keys
    await client.delete(stream, *extra_keys)
    await client.aclose()


def _worker(base, worker_id, result=True):
    cfg = WorkerConfig(worker_type="zz_test", worker_id=worker_id, consumer_group=GROUP.decode(),
                       redis_url=REDIS_URL, assigned_shards=[0], block_timeout=100)
    return RecordingWorker(cfg, base, result=result)


async def _run_for(worker, seconds):
    await worker.initialize()
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(seconds)
    worker._running = False
    await asyncio.wait_for(task, timeout=5)


async def _run_until(worker, done, timeout=10.0):
    """Run the worker until `done()` (an async check) holds - or `timeout`:
    fixed sleeps were too short under the suite's load."""
    await worker.initialize()
    task = asyncio.create_task(worker.run())
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end and not await done():
        await asyncio.sleep(0.05)
    worker._running = False
    await asyncio.wait_for(task, timeout=5)


async def _pending(client, stream):
    rows = await client.xpending_range(stream, GROUP, min="-", max="+", count=100)
    return {(r["message_id"], r["consumer"]) for r in rows}


async def test_restarted_worker_reprocesses_message_it_was_holding(env):
    base, stream, client, _ = env
    msg_id = await client.xadd(stream, {"n": "1"})
    # The previous run of worker "w-0" received the message and was killed before ACKing
    await client.xreadgroup(GROUP, b"w-0", {stream: b">"}, count=10)
    assert await _pending(client, stream) == {(msg_id, b"w-0")}

    worker = _worker(base, "w-0")          # same worker_id, i.e. the restarted worker

    async def done():
        return bool(worker.processed) and not await _pending(client, stream)
    await _run_until(worker, done)

    assert worker.processed == [(msg_id.decode(), "1")]
    assert await _pending(client, stream) == set()


async def test_dead_consumers_messages_are_claimed_and_processed(env):
    base, stream, client, _ = env
    msg_id = await client.xadd(stream, {"n": "2"})
    await client.xreadgroup(GROUP, b"gone-0", {stream: b">"}, count=10)  # no registry entry -> dead
    await asyncio.sleep(0.15)                                           # older than CLAIM_MIN_IDLE_MS

    worker = _worker(base, "w-1")

    async def done():
        return bool(worker.processed) and not await _pending(client, stream)
    await _run_until(worker, done)

    assert worker.processed == [(msg_id.decode(), "2")]
    assert await _pending(client, stream) == set()


async def test_live_consumers_messages_are_not_claimed(env):
    base, stream, client, extra = env
    msg_id = await client.xadd(stream, {"n": "3"})
    await client.xreadgroup(GROUP, b"busy-0", {stream: b">"}, count=10)
    registry = b"{shard:0}:worker:registry:zz_test:busy-0"   # heartbeat of a live worker
    await client.hset(registry, mapping={"worker_id": "busy-0"})
    await client.expire(registry, 30)
    extra.append(registry)
    await asyncio.sleep(0.15)

    worker = _worker(base, "w-2")
    await _run_for(worker, 1.0)

    assert worker.processed == []
    assert await _pending(client, stream) == {(msg_id, b"busy-0")}


async def test_failing_message_is_retried_then_dead_lettered(env):
    base, stream, client, _ = env
    msg_id = await client.xadd(stream, {"n": "4"})

    worker = _worker(base, "w-3", result=False)   # processing always fails

    async def done():
        return len(worker.processed) >= worker.MAX_DELIVERIES and not await _pending(client, stream)
    await _run_until(worker, done)

    # delivered MAX_DELIVERIES times, then moved to the dead letter queue and ACKed
    # (the dead letter stream is shared by the whole suite: search it from this
    # test's start, not its newest 50 entries - an intermittent failure in the
    # 0.5.5 release check; the messages say what was seen if it comes again)
    pending = await _pending(client, stream)
    dlq = await client.xrange(b"dead_letter:tasks", min=msg_id)
    ours = [(i, f) for i, f in dlq if f.get(b"message_id") == msg_id and f.get(b"original_stream") == stream]
    seen = f"processed {worker.processed}, pending {pending}, dead letters {[f.get(b'error') for _, f in ours]}"
    assert [m for m, _ in worker.processed] == [msg_id.decode()] * worker.MAX_DELIVERIES, seen
    assert pending == set(), seen
    assert len(ours) == 1, seen
    assert b"Gave up after 3 deliveries" in ours[0][1][b"error"]
    await client.xdel(b"dead_letter:tasks", ours[0][0])


async def test_new_messages_are_still_read_after_draining(env):
    base, stream, client, _ = env
    worker = _worker(base, "w-4")
    await worker.initialize()
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)                      # startup drain done, now reading ">"
    ids = [await client.xadd(stream, {"n": str(i)}) for i in range(3)]
    for _ in range(200):                          # up to 10 s under the suite's load
        if len(worker.processed) >= 3 and not await _pending(client, stream):
            break
        await asyncio.sleep(0.05)
    worker._running = False
    await asyncio.wait_for(task, timeout=5)

    assert [m for m, _ in worker.processed] == [i.decode() for i in ids]
    assert await _pending(client, stream) == set()


class SlowWorker(RecordingWorker):
    """Takes `delay` seconds per message whose n is "slow"."""

    slow_seconds = 1.5
    slow_done = False

    async def process_message(self, stream, message_id, data):
        self.processed.append((message_id, data.get("n")))
        if data.get("n") == "slow":
            await asyncio.sleep(self.slow_seconds)
            self.slow_done = True
        return True


def _slow_worker(base, worker_id):
    cfg = WorkerConfig(worker_type="zz_test", worker_id=worker_id, consumer_group=GROUP.decode(),
                       redis_url=REDIS_URL, assigned_shards=[0], block_timeout=100, max_concurrent=5)
    return SlowWorker(cfg, base)


async def test_a_slow_message_does_not_hold_up_the_next_ones(env):
    """Messages are taken as slots free up - not a batch at a time."""
    base, stream, client, _ = env
    worker = _slow_worker(base, "w-5")
    worker.slow_seconds = 4                      # room for the suite's load
    await worker.initialize()
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)
    await client.xadd(stream, {"n": "slow"})
    await asyncio.sleep(0.2)
    fast = [await client.xadd(stream, {"n": f"fast{i}"}) for i in range(3)]
    done_while_slow = []
    while not worker.slow_done and len(done_while_slow) < 3:     # what finished while the slow one ran
        done_while_slow = [m for m, n in worker.processed if n.startswith("fast")]
        await asyncio.sleep(0.05)
    while not worker.slow_done:
        await asyncio.sleep(0.1)
    worker._running = False
    await asyncio.wait_for(task, timeout=5)
    assert done_while_slow == [i.decode() for i in fast]
    assert await _pending(client, stream) == set()


async def test_a_running_message_is_not_processed_again_by_the_own_pending_drain(env):
    """It is pending until it is acknowledged - the drain (every 0.2 s here)
    must leave it to the run in progress."""
    base, stream, client, _ = env
    worker = _slow_worker(base, "w-6")
    await worker.initialize()
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)
    msg_id = await client.xadd(stream, {"n": "slow"})
    await asyncio.sleep(2.5)                     # several drains while it runs
    worker._running = False
    await asyncio.wait_for(task, timeout=5)
    assert worker.processed == [(msg_id.decode(), "slow")]
    assert await _pending(client, stream) == set()
