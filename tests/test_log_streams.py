"""Logs in Redis streams, sharded like the runs (core/stateless_log_service.py).

Until 0.5.2 every log line wrote two keys and three index entries, the
indexes and the metadata on shard 0 - shard 0 held 15 times the keys of any
other shard, and the indexes were never trimmed (a day of benchmarks: 970,000
keys). Now a line is written on one shard only, and every stream is bounded."""

import asyncio
import json

import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import TEST_DB, TEST_REDIS_URL, open_run
from gleitzeit.core import stateless_log_service as sls
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.stateless_log_service import StatelessLogService as Logs


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()                       # this test process's own database
    yield client
    await client.flushdb()
    await client.aclose()


def run_on_shard(shard: int) -> str:
    while True:
        wf = f"workflow-logtest-{uuid.uuid4().hex[:10]}"
        if sh.get_shard(wf) == shard:
            return wf


async def all_keys(r):
    return sorted([k.decode() async for k in r.scan_iter(count=1000)])


@pytest.mark.asyncio
async def test_a_run_s_line_is_written_on_its_shard_only(r):
    wf = run_on_shard(7)
    await open_run(r, wf)
    await Logs.log_info(r, "fetched", workflow_id=wf, task_id="t1", component="task_execution",
                        operation="op", metadata={"n": 1})
    await Logs.log_error(r, "boom", workflow_id=wf, component="task_execution", error_type="X")
    assert await all_keys(r) == ["{shard:7}:logs:error", "{shard:7}:logs:info", f"{{shard:7}}:logs:run:{wf}",
                                 f"{{shard:7}}:workflow:state:{wf}"]
    # nothing central: no shard-0 index, no per-line key
    assert await r.xlen(f"{{shard:7}}:logs:run:{wf}") == 2
    assert 0 < await r.ttl(f"{{shard:7}}:logs:run:{wf}") <= 30 * 86400


@pytest.mark.asyncio
async def test_lines_without_a_run_go_to_the_process_s_shard(r):
    await Logs.log_warning(r, "slow", component="api")
    assert await all_keys(r) == [f"{{shard:{sls._process_shard()}}}:logs:warning"]


@pytest.mark.asyncio
async def test_queries_of_a_run_and_across_shards(r):
    runs = [run_on_shard(s) for s in (1, 5, 9)]
    await open_run(r, *runs)
    comp = f"comp-{uuid.uuid4().hex[:6]}"
    for i in range(9):
        await Logs.log_info(r, f"line {i}", workflow_id=runs[i % 3], component=comp)
        await asyncio.sleep(0.002)                     # distinct milliseconds
    await Logs.log_debug(r, "detail", workflow_id=runs[0], component=comp)

    # one run: its stream, newest first, one level
    mine = await Logs.query_logs(r, "INFO", workflow_id=runs[0])
    assert [e["message"] for e in mine] == ["line 6", "line 3", "line 0"]
    assert [e["message"] for e in await Logs.query_logs(r, "DEBUG", workflow_id=runs[0])] == ["detail"]

    # all: the shards' streams merged by time
    everything = await Logs.query_logs(r, "INFO", limit=100)
    assert [e["message"] for e in everything] == [f"line {i}" for i in range(8, -1, -1)]
    page = await Logs.query_logs(r, "INFO", limit=3, offset=2)
    assert [e["message"] for e in page] == ["line 6", "line 5", "line 4"]
    assert [e["message"] for e in await Logs.query_logs(r, "INFO", component=comp, limit=2)] == ["line 8", "line 7"]

    # a time range (ms)
    t = everything[4]["timestamp"]
    newer = await Logs.query_logs(r, "INFO", start_time=t + 1)
    assert [e["message"] for e in newer] == ["line 8", "line 7", "line 6", "line 5"]

    # counts
    assert await Logs.get_log_count(r, "INFO") == 9
    assert await Logs.get_log_count(r, "INFO", workflow_id=runs[1]) == 3
    assert await Logs.get_log_count(r, "INFO", component=comp) == 9
    assert await Logs.get_log_count(r, "INFO", start_time=t + 1) == 4
    entry = mine[0]
    assert entry["metadata"] == {} and entry["level"] == "INFO" and entry["component"] == comp
    assert entry["log_id"] and entry["workflow_id"] == runs[0]


@pytest.mark.asyncio
async def test_errors_and_critical_share_a_stream(r):
    wf = run_on_shard(3)
    await open_run(r, wf)
    await Logs.log_error(r, "failed", workflow_id=wf, error_type="Timeout", stack_trace="tb")
    await Logs._write(r, "CRITICAL", "down", wf, None, "system", {})
    errors = await Logs.query_errors(r, workflow_id=wf)
    assert [(e["level"], e["message"]) for e in errors] == [("CRITICAL", "down"), ("ERROR", "failed")]
    assert errors[1]["error_type"] == "Timeout" and errors[1]["stack_trace"] == "tb"
    assert await Logs.get_error_count(r) == 2 and await Logs.get_error_count(r, workflow_id=wf) == 2


@pytest.mark.asyncio
async def test_streams_are_bounded_by_size_and_by_time(r, monkeypatch):
    monkeypatch.setattr(sls, "max_entries", lambda kind: 16 if kind != "run" else 50)
    wf = run_on_shard(2)
    await open_run(r, wf)
    for i in range(400):
        await Logs.log_info(r, f"n{i}", workflow_id=wf)
    # approximate trimming (whole nodes of ~100 entries): bounded, not exact
    assert await r.xlen("{shard:2}:logs:info") <= 200
    assert await r.xlen(f"{{shard:2}}:logs:run:{wf}") <= 150

    monkeypatch.setattr(sls, "max_entries", lambda kind: 1_000_000)
    monkeypatch.setattr(sls, "retention", lambda level: 1)               # one second
    other = run_on_shard(4)
    await open_run(r, other)
    for i in range(300):
        await Logs.log_warning(r, f"old {i}", workflow_id=other)
    await asyncio.sleep(1.2)
    await Logs.log_warning(r, "new", workflow_id=other)
    assert await r.xlen("{shard:4}:logs:warning") <= 101                 # the old ones trimmed
    assert (await Logs.query_logs(r, "WARNING", limit=1))[0]["message"] == "new"


@pytest.mark.asyncio
async def test_debug_sampling(r):
    assert await Logs.log_debug(r, "never", sample_rate=0.0) is None
    assert await all_keys(r) == []


@pytest.mark.asyncio
async def test_the_run_s_log_stream_is_deleted_with_the_run(r):
    from gleitzeit.core.archive import run_keys
    wf = run_on_shard(6)
    await open_run(r, wf)
    assert f"{{shard:6}}:logs:run:{wf}" in await run_keys(r, wf, definition={"tasks": []})


def test_old_log_keys_are_cleaned_and_new_streams_kept():
    import redis as sync_redis
    from gleitzeit.cli.clean_command import clean_old_redis_logs
    url = TEST_REDIS_URL
    r = sync_redis.Redis.from_url(url)
    r.flushdb()
    r.set("{shard:3}:log:info:1-ab", "x")
    r.hset("{shard:0}:log:meta:1-ab", "shard", "3")
    r.zadd("{shard:0}:log:global:info", {"1-ab": 1})
    r.xadd("{shard:3}:logs:info", {"log_id": "new"})
    r.set("{shard:3}:workflow:state:w", "keep")
    assert clean_old_redis_logs(url) == 3
    assert sorted(k.decode() for k in r.keys()) == ["{shard:3}:logs:info", "{shard:3}:workflow:state:w"]
    r.flushdb()


# ---------------------------------------------------------------- the Loki exporter


@pytest.mark.asyncio
async def test_the_exporter_acknowledges_only_what_loki_took(r):
    from gleitzeit.workers.loki_exporter_worker import LokiExporterWorker
    exporter = LokiExporterWorker(redis_url="unused", batch_size=100)
    exporter.redis = r
    pushed = []

    async def loki(logs):
        pushed.append([e["message"] for e in logs])
        return len(pushed) > 1                             # the first push fails
    exporter.export_logs_to_loki = loki
    wf = run_on_shard(8)
    await open_run(r, wf)
    key = "{shard:8}:logs:info"
    await Logs.log_info(r, "before the group", workflow_id=wf)

    assert await exporter.export_stream(key) == 0         # creates the group - from the start
    await Logs.log_info(r, "after", workflow_id=wf)
    assert await exporter.export_stream(key) == 0         # read, Loki refused: not acknowledged
    assert await exporter.export_stream(key) == 2         # the same lines again, now taken
    assert pushed == [["before the group", "after"], ["before the group", "after"]]
    assert (await r.xpending(key, "loki"))["pending"] == 0
    assert await exporter.export_stream(key) == 0         # nothing new


@pytest.mark.asyncio
async def test_lines_trimmed_before_export_leave_the_pending_list(r):
    from gleitzeit.workers.loki_exporter_worker import LokiExporterWorker
    exporter = LokiExporterWorker(redis_url="unused", batch_size=10)
    exporter.redis = r
    exporter.export_logs_to_loki = AsyncMock(return_value=False)
    key = "{shard:9}:logs:error"
    await exporter.export_stream(key)                     # the group
    ids = [await r.xadd(key, {"data": json.dumps({"message": f"m{i}"})}) for i in range(3)]
    await exporter.export_stream(key)                     # read, refused -> pending
    await r.xdel(key, *ids)                               # trimmed meanwhile
    exporter.export_logs_to_loki = AsyncMock(return_value=True)
    assert await exporter.export_stream(key) == 0
    assert (await r.xpending(key, "loki"))["pending"] == 0


# ---------------------------------------------------------------- process log files


def test_a_process_log_file_rotates_and_old_starts_are_pruned(tmp_path: Path):
    import os
    from gleitzeit.core.async_process_manager import RotatingLogFile, prune_log_files
    f = RotatingLogFile(tmp_path / "worker_x_20261208_120000.log", max_bytes=100, backups=2)
    for i in range(30):
        f.write(f"line {i:03d} " + "x" * 20 + "\n")
    f.close()
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["worker_x_20261208_120000.log", "worker_x_20261208_120000.log.1",
                     "worker_x_20261208_120000.log.2"]
    assert all(p.stat().st_size <= 130 for p in tmp_path.iterdir())
    assert "line 029" in (tmp_path / "worker_x_20261208_120000.log").read_text()

    for n, stamp in enumerate(["20261201_000000", "20261202_000000", "20261203_000000"]):
        p = tmp_path / f"worker_x_{stamp}.log"
        p.write_text("old")
        os.utime(p, (1_000_000 + n, 1_000_000 + n))
    (tmp_path / "worker_x2_20261201_000000.log").write_text("another process")
    assert prune_log_files(tmp_path, "worker_x", keep=2) == 2       # two oldest starts
    left = sorted(p.name for p in tmp_path.iterdir())
    assert "worker_x_20261203_000000.log" in left and "worker_x_20261201_000000.log" not in left
    assert "worker_x_20261208_120000.log.2" in left and "worker_x2_20261201_000000.log" in left
