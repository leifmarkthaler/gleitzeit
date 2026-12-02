"""Listing runs and tasks across Redis and the archive (core/run_index.py),
against Redis database 15."""

import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL
from gleitzeit.core import run_index as RI
from gleitzeit.core.sharding import default_sharding as sh

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=15)   # a running `serve` uses database 0
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


async def live(r, n, status="completed"):
    wf = f"workflow-live-{n:02d}"
    await r.hset(sh.get_workflow_key("state", wf), mapping={
        "status": status, "name": f"live {n}", "submitted_at": f"2026-12-02T10:{n:02d}:00", "total_tasks": "1"})
    await r.hset(sh.get_workflow_key("data", wf), "workflow", json.dumps(
        {"tasks": [{"id": f"{wf}-t", "key": "t", "protocol": "python/v1"}]}))
    await r.hset(sh.get_task_key(f"{wf}-t", wf), mapping={"status": status})
    await RI.index_live(r, wf, f"2026-12-02T10:{n:02d}:00")
    return wf


async def archived(r, n, status="completed"):
    wf = f"workflow-arch-{n:02d}"
    await RI.index_archived(r, {
        "workflow_id": wf, "name": f"arch {n}", "status": status,
        "submitted_at": f"2026-12-02T10:{n:02d}:00", "state": {},
        "definition": {"tasks": [{"id": f"{wf}-t", "protocol": "http/v1"}]},
        "tasks": [{"task_id": f"{wf}-t", "key": "t", "state": {"status": status}}]})
    return wf


async def test_newest_first_across_live_and_archive(r):
    for n in (1, 3, 5):
        await live(r, n)
    for n in (2, 4):
        await archived(r, n)
    runs, total = await RI.list_runs(r, limit=10)
    assert [w["name"] for w in runs] == ["live 5", "arch 4", "live 3", "arch 2", "live 1"]
    assert total == 5 and [w["archived"] for w in runs][:2] == [False, True]


async def test_pages_have_no_gaps_or_duplicates(r):
    for n in range(20):
        await (live if n % 2 else archived)(r, n)
    seen = []
    for offset in range(0, 20, 6):
        page, total = await RI.list_runs(r, limit=6, offset=offset)
        seen += [w["workflow_id"] for w in page]
    assert total == 20 and len(seen) == 20 == len(set(seen))


async def test_status_filter(r):
    for n in range(10):
        await (live if n % 2 else archived)(r, n, "failed" if n % 3 == 0 else "completed")
    runs, _ = await RI.list_runs(r, limit=10, status="failed")
    assert sorted(w["name"] for w in runs) == ["arch 0", "arch 6", "live 3", "live 9"]


async def test_run_in_both_indexes_is_listed_once(r):
    wf = await live(r, 7)
    await r.zadd(RI.archived_index_key(sh.get_shard(wf)), {wf: 1})    # mid-archive
    await r.hset(RI.summaries_key(sh.get_shard(wf)), wf, json.dumps({"workflow_id": wf, "tasks": []}))
    runs, _ = await RI.list_runs(r, limit=10)
    assert [w["workflow_id"] for w in runs] == [wf]


async def test_tasks_with_details(r):
    await live(r, 1)
    await archived(r, 2, "failed")
    tasks, more = await RI.list_tasks(r, limit=10)
    assert [(t["workflow_name"], t["task_type"], t["status"], t["archived"]) for t in tasks] == [
        ("arch 2", "http", "failed", True), ("live 1", "python", "completed", False)]
    assert not more
    only, _ = await RI.list_tasks(r, limit=10, workflow_id="workflow-live-01")
    assert [t["task_id"] for t in only] == ["workflow-live-01-t"]


async def test_counts_and_unindex(r):
    await live(r, 1, "running")
    a = await archived(r, 2, "failed")
    c = await RI.counts(r)
    assert c["runs"] == {"running": 1, "failed": 1}
    assert c["tasks"] == {"running": 1, "failed": 1} and c["types"] == {"python": 1, "http": 1}
    await RI.unindex_archived(r, a)
    assert (await RI.counts(r))["runs"] == {"running": 1}


async def test_backfill_live(r):
    wf = "workflow-old-1"
    await r.hset(sh.get_workflow_key("state", wf), mapping={"status": "completed",
                                                           "submitted_at": "2026-01-01T00:00:00"})
    await r.sadd(f"{{shard:{sh.get_shard(wf)}}}:index:workflows", wf)
    assert await RI.backfill_live(r) == 1 and await RI.backfill_live(r) == 0
    assert (await RI.list_runs(r))[0][0]["workflow_id"] == wf


def test_timestamps_are_utc():
    assert RI.utc_timestamp("1970-01-01T00:00:10") == 10.0
