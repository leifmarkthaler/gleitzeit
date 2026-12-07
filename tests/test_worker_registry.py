"""The worker registry index (core/worker_registry.py), against Redis database 15."""

import time

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import worker_registry as reg

pytestmark = pytest.mark.redis


@pytest.fixture
async def client():
    c = aioredis.from_url(REDIS_URL, db=TEST_DB)   # a running `serve` uses database 0
    await c.flushdb()
    yield c
    await c.flushdb()
    await c.aclose()


async def test_register_list_unregister(client):
    await reg.register(client, "timer", "timer-0", {"worker_id": "timer-0", "worker_type": "timer", "pid": 1})
    await reg.register(client, "dependency", "dependency-0", {"worker_id": "dependency-0", "worker_type": "dependency"})
    workers = await reg.list_workers(client)
    assert [w["worker_id"] for w in workers] == ["dependency-0", "timer-0"]
    assert workers[1]["pid"] == "1" and workers[1]["key"] == reg.registry_key("timer", "timer-0")
    assert 0 < await client.ttl(reg.registry_key("timer", "timer-0")) <= reg.HEARTBEAT_TTL

    await reg.unregister(client, "timer", "timer-0")
    assert [w["worker_id"] for w in await reg.list_workers(client)] == ["dependency-0"]


async def test_expired_entries_drop_out(client):
    await reg.register(client, "timer", "timer-0", {"worker_id": "timer-0"})
    await reg.register(client, "timer", "timer-1", {"worker_id": "timer-1"})
    await client.delete(reg.registry_key("timer", "timer-0"))                       # TTL ran out
    await client.zadd(reg.ALIVE_INDEX, {reg.registry_key("timer", "timer-1"): time.time() - 120})  # no heartbeat

    assert await reg.list_workers(client) == []
    assert await client.zcard(reg.ALIVE_INDEX) == 0


async def test_entry_is_the_truth_for_liveness(client):
    await reg.register(client, "timer", "timer-0", {"worker_id": "timer-0"})
    await client.delete(reg.ALIVE_INDEX)                                             # index lost
    assert await reg.is_alive(client, "timer", "timer-0")
    assert not await reg.is_alive(client, "timer", "timer-9")


async def test_no_keyspace_scan(client, monkeypatch):
    from unittest.mock import AsyncMock
    await reg.register(client, "timer", "timer-0", {"worker_id": "timer-0"})
    scan = AsyncMock(side_effect=AssertionError("SCAN used"))
    monkeypatch.setattr(client, "scan", scan)
    monkeypatch.setattr(client, "scan_iter", scan)
    assert len(await reg.list_workers(client)) == 1


def test_worker_ids_differ_per_machine_and_stay_stable(monkeypatch):
    """Worker ids are the Redis consumer names: the same on one machine across
    restarts (its own pending messages), different between machines (else one
    machine re-runs messages the other is still processing)."""
    monkeypatch.setenv("GLEITZEIT_NODE_ID", "box-a")
    a = reg.make_worker_id("task_execution", 0)
    assert a == reg.make_worker_id("task_execution", 0) == "task_execution-0@box-a"
    monkeypatch.setenv("GLEITZEIT_NODE_ID", "box-b")
    assert reg.make_worker_id("task_execution", 0) != a
    assert reg.worker_type_of("task_execution-0@my-mac-1") == "task_execution"
    monkeypatch.setenv("GLEITZEIT_NODE_ID", "a b/c")
    assert reg.node_id() == "a_b_c"


async def test_a_worker_is_found_by_its_short_id_on_one_machine(client):
    from gleitzeit.core.worker_commands import find_worker
    await reg.register(client, "timer", "timer-0@a", {"worker_id": "timer-0@a", "worker_type": "timer"})
    assert (await find_worker(client, "timer-0"))["worker_id"] == "timer-0@a"
    assert (await find_worker(client, "timer-0@a"))["worker_id"] == "timer-0@a"
    assert await find_worker(client, "timer-1") is None
    await reg.register(client, "timer", "timer-0@b", {"worker_id": "timer-0@b", "worker_type": "timer"})
    with pytest.raises(ValueError, match="several machines"):
        await find_worker(client, "timer-0")
