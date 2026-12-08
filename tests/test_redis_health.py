"""Redis monitoring (core/redis_health.py, workers/redis_monitor_worker.py,
GET /system/redis, /metrics): what a sample sees, which conditions it finds,
that they are logged when they start and end - not on every look - and that
an outage is recorded once Redis is back."""

import asyncio
import re

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, TEST_DB
from gleitzeit.core import redis_health as h
from gleitzeit.core.stateless_log_service import StatelessLogService as Logs


@pytest.fixture
async def r():
    client = aioredis.from_url(f"redis://localhost:6379/{TEST_DB}")
    await client.flushdb()                       # this test process's own database
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.mark.asyncio
async def test_a_queue_s_lag_pending_and_oldest_pending(r):
    key = "{shard:3}:task:ready"
    await r.xgroup_create(key, "task_execution-group", id="0", mkstream=True)
    for i in range(5):
        await r.xadd(key, {"task_id": f"t{i}"})
    await r.xreadgroup("task_execution-group", "w1", {key: ">"}, count=2)     # two taken, not acknowledged
    await asyncio.sleep(0.3)
    rows = {(q["stream"], q["group"]): q for q in await h.queues(r)}
    row = rows[("task:ready", "task_execution-group")]
    assert (row["length"], row["lag"], row["pending"], row["consumers"]) == (5, 3, 2, 1)
    assert 0.2 <= row["oldest_pending_s"] < 30

    s = await h.sample(r)                       # a moment later: the age has grown a little
    assert s["reachable"] and s["latency_ms"] >= 0 and s["redis"]["version"]
    assert (s["totals"]["lag"], s["totals"]["pending"]) == (3, 2)
    assert row["oldest_pending_s"] <= s["totals"]["oldest_pending_s"] < row["oldest_pending_s"] + 30


def fake(**redis_fields):
    base = {"used_memory": 100, "maxmemory": 0, "maxmemory_policy": "noeviction", "evicted_keys": 0,
            "rejected_connections": 0, "rdb_last_status": "ok", "aof_last_write_status": "ok", "maxclients": 10}
    return {"ts": 0, "at": "2026-12-09T00:00:00", "latency_ms": 1.0, "redis": {**base, **redis_fields},
            "queues": [], "totals": {"lag": 0, "pending": 0, "oldest_pending_s": None}}


def test_the_conditions():
    assert h.assess(fake()) == {}
    assert h.assess(fake(used_memory=85, maxmemory=100))["memory"]["level"] == "WARNING"
    assert h.assess(fake(used_memory=96, maxmemory=100))["memory"]["level"] == "ERROR"
    assert "no memory limit" in h.assess(fake(used_memory=3 * 1024 ** 3))["memory"]["message"]
    assert "noeviction" in h.assess(fake(maxmemory=100, maxmemory_policy="allkeys-lru"))["eviction_policy"]["message"]
    assert h.assess({**fake(), "latency_ms": 250})["latency"]["level"] == "WARNING"
    assert h.assess(fake(rdb_last_status="err"))["persistence"]["level"] == "ERROR"
    assert h.assess(fake(evicted_keys=7), previous=fake(evicted_keys=2))["evictions"]["level"] == "ERROR"
    assert "rejected_connections" in h.assess(fake(rejected_connections=3), previous=fake())
    q = {**fake(), "queues": [{"stream": "task:ready", "group": "g", "lag": 5000, "pending": 1,
                               "oldest_pending_s": 4000, "length": 5001, "consumers": 2}]}
    found = h.assess(q)
    assert set(found) == {"lag:task:ready:g", "pending:task:ready:g"}
    assert h.assess(q, limits={"lag": 10_000, "pending_age_s": 10_000}) == {}


@pytest.mark.asyncio
async def test_conditions_are_logged_when_they_start_change_and_end(r):
    async def redis_lines(level):
        return [e["message"] for e in await Logs.query_logs(r, level, component="redis", limit=50)]
    slow = {**fake(), "at": "2026-12-09T00:00:00", "latency_ms": 300}
    await h.record(r, slow, h.assess(slow))
    await h.record(r, slow, h.assess(slow))                     # the same again: not logged again
    assert await redis_lines("WARNING") == ["Redis answers slowly: 300 ms for a PING"]
    assert (await h.alerts(r))["latency"]["since"] == "2026-12-09T00:00:00"

    full = fake(used_memory=99, maxmemory=100)
    await h.record(r, full, h.assess(full))                      # latency ended, memory started (ERROR)
    assert (await redis_lines("ERROR"))[0].startswith("Redis memory at 99%")
    assert (await redis_lines("INFO"))[0].startswith("Back to normal: Redis answers slowly")
    assert set(await h.alerts(r)) == {"memory"}

    await h.record(r, fake(), {})
    assert await h.alerts(r) == {}
    assert len(await h.history(r)) == 4
    assert await h.latest(r, max_age_s=10 ** 12) is not None


@pytest.mark.asyncio
async def test_the_monitor_records_an_outage_when_redis_is_back(r):
    from gleitzeit.workers.redis_monitor_worker import RedisMonitorWorker
    m = RedisMonitorWorker(redis_url=f"redis://localhost:6379/{TEST_DB}", interval_seconds=30, keep_hours=1)
    m.redis = aioredis.from_url("redis://localhost:1/0", socket_connect_timeout=0.5)   # nothing listens there
    assert await m.run_once() is None and m.unreachable_since is not None
    await m.redis.aclose()
    m.unreachable_since -= 42
    m.redis = r
    s = await m.run_once()
    assert s and m.unreachable_since is None
    errors = await Logs.query_logs(r, "ERROR", component="redis")
    assert errors and re.match(r"Redis was unreachable for 4\d s", errors[0]["message"])
    assert len(await h.history(r)) == 1


@pytest.mark.asyncio
async def test_metrics_are_prometheus_text(r):
    from gleitzeit.api.routes.metrics import render
    await r.xgroup_create("{shard:2}:task:ready", "task_execution-group", id="0", mkstream=True)
    await r.xadd("{shard:2}:task:ready", {"x": "1"})
    text = await render(r)
    assert "gleitzeit_redis_up 1" in text
    assert 'gleitzeit_queue_lag{stream="task:ready",group="task_execution-group"} 1' in text
    assert re.search(r'^gleitzeit_runs\{status="running"\} 0$', text, re.M)
    for line in text.splitlines():                                    # every line is a comment or a sample
        assert line.startswith("# ") or re.match(r'^[a-z_]+(\{[^}]*\})? -?[0-9.e+-]+$', line), line


# ---------------------------------------------------------------- through the server

@pytest.mark.api
@pytest.mark.asyncio
async def test_the_api_answers_redis_health_and_metrics():
    import aiohttp
    from gleitzeit.client import GleitzeitClient
    async with GleitzeitClient(API_URL) as c:
        health = await c._request("GET", "/system/redis")
        queues = await c._request("GET", "/system/queues")
    assert health["now"]["reachable"] and "conditions" in health and "history" in health
    assert any(q["stream"] == "task:ready" for q in queues["groups"])
    assert isinstance(queues["queues"], dict) and "task:ready" in queues["queues"]     # the old form
    from gleitzeit.core.api_token import find_token
    token, _ = find_token()
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{API_URL}/metrics", headers={"X-API-Key": token or ""}) as resp:
            body = await resp.text()
            assert resp.status == 200 and resp.headers["Content-Type"].startswith("text/plain")
    assert body.startswith("# HELP") and "gleitzeit_redis_up 1" in body                # not a JSON string


@pytest.mark.api
@pytest.mark.asyncio
async def test_serve_runs_the_monitor():
    """The server under test started a Redis monitor and it samples: a recent
    entry in its history (it looks every 30 s, after electing a leader)."""
    from conftest import REDIS_URL
    server = aioredis.from_url(REDIS_URL)
    try:
        for _ in range(100):
            if await h.latest(server, max_age_s=120):
                break
            await asyncio.sleep(1)
        latest = await h.latest(server, max_age_s=120)
    finally:
        await server.aclose()
    assert latest, "no sample in the last 2 minutes - is the Redis monitor running under serve?"
    assert latest["latency_ms"] >= 0 and latest["used_memory"] > 0
