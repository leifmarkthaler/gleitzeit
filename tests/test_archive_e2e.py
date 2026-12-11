"""
Archived runs stay readable and replayable (against a running `gleitzeit serve`).

The ArchiveWorker only archives after `keep_in_redis_days`; the test archives a
finished run directly with the same function, then reads everything back through
the API.
"""

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import blobs
from gleitzeit.core.archive import archive_run, get_archive
from test_e2e import finish, py

pytestmark = pytest.mark.api


async def test_archived_run_is_readable_and_replayable():
    big = blobs.THRESHOLD * 2
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "to-archive", "tasks": [
            py("doc", f"result = {{'text': 'x' * {big}}}"),
            py("count", "result = len(inputs['doc']['text'])", deps=["doc"]),
            py("double", "result = inputs['count'] * 2", deps=["count"]),
        ]})).workflow_id
        status, tasks = await finish(c, wf)
        assert status == "completed" and tasks["double"]["result"] == big * 2

        # archive it, as the ArchiveWorker would
        r = aioredis.from_url(REDIS_URL)
        manifest = await archive_run(r, get_archive(), wf)
        left = [k async for k in r.scan_iter(match=f"*{wf}*".encode(), count=1000)]
        await r.aclose()
        assert left == [] and len(manifest["blobs"]) == 1

        # listed as archived, with its tasks
        listed = await c._request("GET", "/workflows/list", params={"limit": 50})
        entry = next(w for w in listed["workflows"] if w["workflow_id"] == wf)
        assert entry["archived"] and entry["status"] == "completed" and entry["task_count"] == 3
        assert wf in await c.list_workflows(limit=50)                        # returned [] before
        task_list = await c._request("GET", "/tasks/list", params={"workflow_id": wf})
        assert sorted(t["name"] for t in task_list["tasks"]) == ["count", "doc", "double"]
        assert all(t["archived"] and t["status"] == "completed" for t in task_list["tasks"])

        # everything still answers - from the archive
        workflow = await c.get_workflow(wf)
        assert workflow.get("archived") and workflow["state"]["status"] == "completed"
        archived_tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf)}
        assert set(archived_tasks) == {"doc", "count", "double"}
        assert await c.get_task_result(archived_tasks["doc"]["task_id"]) == {"text": "x" * big}   # blob from archive
        assert await c.get_task_result(archived_tasks["double"]["task_id"]) == big * 2
        record = await c.get_task_attempts(archived_tasks["count"]["task_id"])
        assert record["archived"] and record["attempts"][0]["status"] == "completed"
        assert blobs.is_ref(record["input"]["inputs"]["doc"]) and record["input_missing"] == []

        # replay the archived run from a task: doc is reused from the archive
        r1 = await c.replay_workflow(wf, from_task="count")
        s1, t1 = await finish(c, r1["workflow_id"])
        assert r1["reused"] == ["doc"] and s1 == "completed" and t1["double"]["result"] == big * 2

        # and a single task of it
        r2 = await c.replay_task(archived_tasks["count"]["task_id"])
        s2, t2 = await finish(c, r2["workflow_id"])
        assert (s2, t2["count"]["result"]) == ("completed", big)

        lineage = await c.get_lineage(wf)
        assert {x["workflow_id"] for x in lineage["replays"]} == {r1["workflow_id"], r2["workflow_id"]}
        assert lineage["workflow"].get("archived") == "1"
        replay_lineage = await c.get_lineage(r1["workflow_id"])
        assert replay_lineage["ancestors"][0]["workflow_id"] == wf


async def test_delete_removes_every_key_of_a_run():
    import aiohttp
    from gleitzeit.core.api_token import load_token
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "to-delete", "tasks": [
            py("big", f"result = 'y' * {blobs.THRESHOLD * 2}"),
            py("after", "result = len(inputs['big'])", deps=["big"])]})).workflow_id
        status, _ = await finish(c, wf)
    assert status == "completed"
    async with aiohttp.ClientSession(headers={"X-API-Key": load_token()}) as s:
        async with s.delete(f"{API_URL}/workflows/{wf}") as resp:
            assert resp.status == 200 and (await resp.json())["deleted_keys"] > 5
    r = aioredis.from_url(REDIS_URL)
    left = [k async for k in r.scan_iter(match=f"*{wf}*".encode(), count=1000)]
    in_index = await r.hget(b"{shard:0}:index:workflow_shards", wf)
    await r.aclose()
    assert left == [] and in_index is None


async def test_the_archived_manifest_is_the_one_whose_evidence_was_verified(monkeypatch):
    """archive_now verified one manifest and stored another, built later - what
    changed in between went into the archive unverified (audit 0.5.6, V8)."""
    from gleitzeit.core import archive as A
    built = []
    real = A.build_manifest

    async def counting(redis, workflow_id, events=True):
        manifest = await real(redis, workflow_id, events=events)
        built.append(manifest)
        return manifest
    monkeypatch.setattr(A, "build_manifest", counting)
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "verified-archive", "tasks": [py("a", "result = 1")]})).workflow_id
        assert (await finish(c, wf))[0] == "completed"
        r = aioredis.from_url(REDIS_URL)
        try:
            for _ in range(40):                                         # its seal is written in the background
                if await r.hget(A.default_sharding.get_workflow_key("state", wf).encode(), b"sealed_generation"):
                    break
                import asyncio
                await asyncio.sleep(0.25)
            out = await A.archive_now(r, get_archive(), [wf])
        finally:
            await r.aclose()
    assert out["archived"] == [wf], out
    stored = await get_archive().get_run(wf)
    assert len(built) == 1 and stored["tasks"] == built[0]["tasks"]
