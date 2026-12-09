"""Listing runs and tasks across Redis and the archive (core/run_index.py),
against Redis database 15."""

import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import run_index as RI
from gleitzeit.core.sharding import default_sharding as sh

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)   # a running `serve` uses database 0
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


async def test_run_times_in_the_list_as_in_the_report(r):
    """started_at, finished_at, duration_s - one rule (core/run_times.py) for the
    report and the list: live, archived, and an archive summary from before 0.3.3."""
    from gleitzeit.core.run_times import run_times
    state = {"status": "failed", "name": "timed", "submitted_at": "2026-12-02T10:00:00",
             "loaded_at": "2026-12-02T10:00:01", "failed_at": "2026-12-02T10:00:31.5", "total_tasks": "1"}
    wf = "workflow-timed"
    await r.hset(sh.get_workflow_key("state", wf), mapping=state)
    await RI.index_live(r, wf, state["submitted_at"])
    runs, _ = await RI.list_runs(r, 10)
    live_entry = next(x for x in runs if x["workflow_id"] == wf)
    expected = {"started_at": "2026-12-02T10:00:01", "finished_at": "2026-12-02T10:00:31.5", "duration_s": 31.5}
    assert {k: live_entry[k] for k in expected} == expected == run_times(state)

    await RI.index_archived(r, {"workflow_id": "workflow-arch-timed", "name": "a", "status": "completed",
                                "submitted_at": "2026-12-02T09:00:00", "completed_at": "2026-12-02T09:00:10",
                                "state": {"submitted_at": "2026-12-02T09:00:00", "started_at": "2026-12-02T09:00:02",
                                          "completed_at": "2026-12-02T09:00:10"},
                                "definition": {"tasks": []}, "tasks": []})
    runs, _ = await RI.list_runs(r, 10)
    arch = next(x for x in runs if x["workflow_id"] == "workflow-arch-timed")
    assert (arch["started_at"], arch["duration_s"]) == ("2026-12-02T09:00:02", 10.0)

    # a summary written before the times were stored: the first task's start, completed_at
    old = {"workflow_id": "workflow-arch-old", "name": "o", "status": "completed",
           "submitted_at": "2026-12-02T08:00:00", "completed_at": "2026-12-02T08:00:05", "labels": [],
           "tasks": [{"task_id": "t1", "key": "t", "status": "completed", "executed_at": "2026-12-02T08:00:01"}]}
    e = RI._archived_entry(old)
    assert (e["started_at"], e["finished_at"], e["duration_s"]) == ("2026-12-02T08:00:01", "2026-12-02T08:00:05", 5.0)


def test_an_archive_summary_keeps_what_finds_agents():
    """summary_of keeps method, program and model per task - also of a task
    added while the run ran (its node is in the graph's `added`, not the
    definition) - so the Agents page finds them once the run is archived."""
    manifest = {"workflow_id": "workflow-x", "name": "x", "status": "completed", "state": {},
                "definition": {"tasks": [
                    {"id": "t1", "protocol": "ollama/v1", "method": "ollama/chat", "params": {"model": "qwen"}},
                    {"id": "t2", "protocol": "python/v1", "method": "python/execute", "params": {"code": "result = 1"}}]},
                "graph": {"added": [{"v": 1, "task": {"id": "t3", "key": "ask", "protocol": "shell/v1", "method": "shell/exec",
                                                      "params": {"command": "claude", "args": ["-p", "hi"]}}}]},
                "tasks": [{"task_id": "t1", "key": "chat", "state": {"status": "completed"}},
                          {"task_id": "t2", "key": "code", "state": {"status": "completed"}},
                          {"task_id": "t3", "key": "ask", "state": {"status": "completed"}}]}
    tasks = {t["key"]: t for t in RI.summary_of(manifest)["tasks"]}
    assert (tasks["chat"]["method"], tasks["chat"]["model"], tasks["chat"]["type"]) == ("ollama/chat", "qwen", "ollama")
    assert tasks["code"]["method"] == "python/execute" and "model" not in tasks["code"]
    assert (tasks["ask"]["method"], tasks["ask"]["program"], tasks["ask"]["type"]) == ("shell/exec", "claude", "shell")


async def test_archived_runs_keep_a_bounded_summary_in_redis(r, monkeypatch):
    """After keep_task_summaries_days the per-task part leaves Redis (lists
    read it from the archive), after keep_run_summaries_days the summary -
    the run is no longer listed; the counts stay."""
    import time
    from gleitzeit.core import archive as A
    wf = await archived(r, 1, "failed")
    shard = sh.get_shard(wf)
    before = await RI.counts(r)
    day = 86400

    assert await RI.trim_summaries(r, 30, 365, now=time.time() + 29 * day) == {"tasks_dropped": 0, "unlisted": 0}
    assert await RI.trim_summaries(r, 30, 365, now=time.time() + 31 * day) == {"tasks_dropped": 1, "unlisted": 0}
    summary = json.loads(await r.hget(RI.summaries_key(shard), wf))
    assert "tasks" not in summary and summary["task_count"] == 1
    assert summary["task_counts"] == {"status": {"failed": 1}, "type": {"http": 1}}

    runs, _ = await RI.list_runs(r)                                  # still listed, with its progress
    assert runs[0]["workflow_id"] == wf and runs[0]["progress"]["failed"] == 1 and runs[0]["task_count"] == 1
    manifest = {"workflow_id": wf, "name": "arch 1", "status": "failed", "state": {},
                "definition": {"tasks": [{"id": f"{wf}-t", "protocol": "http/v1"}]},
                "tasks": [{"task_id": f"{wf}-t", "key": "t", "state": {"status": "failed"}}]}
    async def from_archive(workflow_id):
        return manifest if workflow_id == wf else None
    monkeypatch.setattr(A, "archived_run", from_archive)
    tasks, _ = await RI.list_tasks(r, limit=10)                      # the tasks now from the archive
    assert [(t["task_id"], t["task_type"], t["status"]) for t in tasks] == [(f"{wf}-t", "http", "failed")]

    assert await RI.trim_summaries(r, 30, 365, now=time.time() + 366 * day) == {"tasks_dropped": 0, "unlisted": 1}
    assert (await RI.list_runs(r))[0] == [] and not await r.hexists(RI.summaries_key(shard), wf)
    assert await RI.counts(r) == before                              # metrics still count it
    for key in (RI.listed_key(shard), RI.task_summaries_key(shard), RI.archived_index_key(shard)):
        assert await r.zcard(key) == 0


async def test_unindex_after_the_tasks_left(r):
    wf = await archived(r, 1, "failed")
    import time
    await RI.trim_summaries(r, 1, 0, now=time.time() + 2 * 86400)
    await RI.unindex_archived(r, wf)                                 # counts from task_counts
    c = await RI.counts(r)
    assert c["runs"] == {} and c["tasks"] == {} and c["types"] == {}


async def test_older_summaries_are_indexed_once_and_the_backfill_runs_once(r, tmp_path):
    from gleitzeit.core import archive as A
    wf = "workflow-before"
    await r.hset(RI.summaries_key(sh.get_shard(wf)), wf, json.dumps(
        {"workflow_id": wf, "status": "completed", "archived_at": "2026-01-01T00:00:00", "tasks": []}))
    assert await RI.index_summaries(r) == 1 and await RI.index_summaries(r) == 0
    assert await r.zscore(RI.task_summaries_key(sh.get_shard(wf)), wf) is not None

    store = A.Archive(A.FileSystemStore(str(tmp_path)), A.archive_settings({"archive": {"path": str(tmp_path)}}))
    old = {"workflow_id": "workflow-long-ago", "status": "completed", "archived_at": "2020-01-01T00:00:00",
           "state": {}, "tasks": []}
    new = {**old, "workflow_id": "workflow-lately", "archived_at": "2026-12-01T00:00:00"}
    for m in (old, new):
        await store.put_run(m)
    assert await RI.backfill_archived(r, store, run_days=365) == 1                 # not the one long ago
    await r.hdel(RI.summaries_key(sh.get_shard("workflow-lately")), "workflow-lately")
    assert await RI.backfill_archived(r, store, run_days=365) == 0                 # once: dropped stays dropped


async def test_an_archived_agent_keeps_its_tokens_in_the_list(r):
    """The Agents list showed a model task's tokens for a live run (from its
    result) and none once the run was archived - the summary keeps them now."""
    await RI.index_archived(r, {
        "workflow_id": "workflow-asked", "name": "asked", "status": "completed",
        "submitted_at": "2026-12-09T12:00:00", "state": {},
        "definition": {"tasks": [{"id": "t1", "protocol": "ollama/v1", "method": "ollama/generate",
                                  "params": {"model": "qwen3.5:4b", "prompt": "?"}}]},
        "tasks": [{"task_id": "t1", "key": "ask", "state": {
            "status": "completed", "result": {"response": "blue", "prompt_eval_count": 23, "eval_count": 1}}}]})
    tasks, _ = await RI.list_tasks(r, limit=10, agents=True)
    assert [(t["name"], t["archived"], t["agent"]["tokens"]) for t in tasks] == [
        ("ask", True, {"in": 23, "out": 1})]
