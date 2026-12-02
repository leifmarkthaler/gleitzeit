"""The worker registry index (core/worker_registry.py), against Redis database 15."""

import time

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL
from gleitzeit.core import worker_registry as reg

pytestmark = pytest.mark.redis


@pytest.fixture
async def client():
    c = aioredis.from_url(REDIS_URL, db=15)   # a running `serve` uses database 0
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
