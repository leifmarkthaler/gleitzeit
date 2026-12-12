"""Late writers after a run is archived (core/run_guard.py; independent
acceptance criteria R1, R2, R5): a task completion, a failure and its retry,
a timer, a signal, an attempt record, a seal, an event, a log line, the
bookkeeping of the DependencyWorker and the loader - arriving after the run
was purged (or committed to the archive) - write nothing, create no key of the
run again, and record that they were refused."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive as A
from gleitzeit.core import archive_protocol as P
from gleitzeit.core import run_guard
from gleitzeit.core.models import TaskResult, TaskStatus
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from test_archive import make_run

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def archive(tmp_path):
    settings = A.archive_settings({"archive": {"path": str(tmp_path / "archive"), "lease_seconds": 3,
                                               "max_archive_seconds": 30, "gc_grace_seconds": 60}})
    return A.Archive(A.FileSystemStore(str(tmp_path / "archive")), settings)


async def purged(r, archive, wf):
    await make_run(r, wf)
    assert (await P.archive_one(r, archive, wf, archive.settings))["outcome"] == "archived"
    assert await r.keys(f"*{wf}*") == []


async def committed(r, archive, wf):
    await make_run(r, wf)

    async def die(_):
        raise P.Crash("committed")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, archive.settings, hooks={"committed": die})


async def snapshot(r, wf):
    return {k: await r.dump(k) for k in sorted(await r.keys(f"*{wf}*"))}


def worker(cls, kind, **extra):
    with patch("gleitzeit.workers.task_execution_worker.load_config") as cfg:
        cfg.return_value = {"handlers": {}}
        w = cls(WorkerConfig(worker_id=f"{kind}-t", worker_type=kind, consumer_group="g", **extra))
    w.event_store = AsyncMock()
    for name in ("log_worker_debug", "log_worker_info", "log_worker_error", "log_worker_warning"):
        setattr(w, name, AsyncMock())
    return w


async def late_writers(r, wf):
    """Every kind of late writer, against run `wf`. Returns how many ran."""
    from gleitzeit.core import blobs, evidence, run_graph, signals, task_record, timers
    from gleitzeit.core.event_store import EventStore
    from gleitzeit.core.events import EventType
    from gleitzeit.core.stateless_log_service import StatelessLogService
    from gleitzeit.workers.dependency_worker import DependencyWorker
    from gleitzeit.workers.reconciliation_worker import WorkflowReconciliationWorker as ReconciliationWorker
    from gleitzeit.workers.retry_worker import RetryWorker
    from gleitzeit.workers.signal_worker import SignalWorker
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
    from gleitzeit.workers.timer_worker import TimerWorker
    from gleitzeit.core.stateless_retry_service import StatelessRetryService
    task = f"{wf}-t1"
    ran = []

    async def run(name, coro):
        try:
            await coro
        except run_guard.RunClosed:
            pass                                   # refused loudly (blobs): also fine
        ran.append(name)

    tew = worker(TaskExecutionWorker, "task_execution")
    tew.redis = r
    await run("task completion", tew.emit_task_completed(task, wf, TaskResult(
        task_id=task, status=TaskStatus.COMPLETED, result={"late": True})))
    await run("signal wait", tew.emit_task_waiting(task, wf, TaskResult(
        task_id=task, status=TaskStatus.WAITING, metadata={"signal_name": "go", "timeout": 5})))
    await run("timer scheduled", tew.emit_task_scheduled(task, wf, TaskResult(
        task_id=task, status=TaskStatus.SCHEDULED, metadata={"wake_time": 1})))
    retry = worker(RetryWorker, "retry")
    retry.redis, retry.retry_service = r, StatelessRetryService(r, {})
    await run("retry", retry._schedule_retry(task, wf, 1.0, 2, "late", execution_id="e-late"))
    from gleitzeit.core.stateless_retry_service import RetryDecision
    await run("failure", retry._mark_permanently_failed(task, wf, "late", RetryDecision.PERMANENT_FAILURE, {}))
    timer = worker(TimerWorker, "timer")
    timer.redis = r
    await run("timer fired", timer._complete_timer_task(wf, task, {"timer_type": "sleep"}))
    await run("retry timer", timer._handle_retry_timer(wf, task, {"task_payload": "{}"}))
    await run("signal sent", signals.deliver(r, wf, "go", {"x": 1}))
    await run("attempt", task_record.start_attempt(r, wf, task, "w", "e-late"))
    await run("attempt update", task_record.finish_attempt(r, wf, task, "completed", execution_id="e-late"))
    await run("blob", blobs.store_value(r, wf, {"text": "x" * (blobs.THRESHOLD + 1)}))
    await run("timer", timers.schedule_timer(r, wf, task, 1.0, {b"workflow_id": wf.encode()}))
    await run("task index", run_graph.index_tasks(r, wf, [task]))
    await run("finished", A.mark_finished(r, wf, status="completed"))
    await run("event", EventStore(r).store_event(event_type=EventType.TASK_COMPLETED, workflow_id=wf, task_id=task))
    await run("log line", StatelessLogService.log_info(r, "late", workflow_id=wf))
    await run("verification", evidence.record_outcome(r, wf, {"verified": True}))
    dep = worker(DependencyWorker, "dependency")
    dep.redis = r
    await run("completion counted", dep.handle_task_completion(wf, {"task_id": task}))
    await run("failure counted", dep.handle_task_failure(wf, {"task_id": task}))
    rec = worker(ReconciliationWorker, "reconciliation")
    rec.redis = r
    await run("counters", rec.recalculate_task_counts(wf, sh.get_shard(wf)))
    await asyncio.sleep(0.6)                       # background jobs of mark_finished, if any started
    return ran


async def test_late_writers_after_the_purge_create_nothing(r, archive):
    """R2, R5: after the purge nothing of the run is created again."""
    wf = "workflow-late-purged"
    await purged(r, archive, wf)
    ran = await late_writers(r, wf)
    assert len(ran) == 20
    assert await r.keys(f"*{wf}*") == []
    refused = {k.decode(): int(v) for k, v in (await r.hgetall(run_guard.LATE_WRITES)).items()}
    assert sum(refused.values()) >= 10, refused                 # recorded, by kind


async def test_late_writers_after_the_commit_change_nothing(r, archive):
    """R1: committed to the archive, not purged yet - every write is refused;
    the run's keys stay exactly as committed (the purge removes them)."""
    wf = "workflow-late-committed"
    await committed(r, archive, wf)
    before = await snapshot(r, wf)
    state = await r.hgetall(sh.get_workflow_key("state", wf))
    await late_writers(r, wf)
    after = await snapshot(r, wf)
    changed = {k: v for k, v in (await r.hgetall(sh.get_workflow_key("state", wf))).items() if state.get(k) != v}
    assert changed == {} and after == before, changed
    assert (await P.recover(r, archive))["completed"] == [wf]
    assert await r.keys(f"*{wf}*") == []


async def test_the_guard_refuses_and_reports_why(r):
    wf = "workflow-guard-1"
    key = sh.get_task_key("t", wf)
    assert await run_guard.write(r, wf, [("HSET", key, "a", "1")]) == "gone"
    assert not await r.exists(key)
    await r.hset(sh.get_workflow_key("state", wf), mapping={"status": "running"})
    assert await run_guard.write(r, wf, [("HSET", key, "a", "1")]) is None
    assert await run_guard.write(r, wf, [("HSET", key, "a", "2")], allow=["completed"]) == "status:running"
    await r.hset(sh.get_workflow_key("state", wf), "archived_fence", "1")
    assert await run_guard.write(r, wf, [("HSET", key, "a", "3")]) == "archived"
    with pytest.raises(run_guard.RunClosed):
        await run_guard.write(r, wf, [("HSET", key, "a", "3")], strict=True)
    assert await r.hget(key, "a") == b"1"


async def test_every_script_keeps_its_keys_in_one_hash_slot(r, archive, monkeypatch):
    """Redis Cluster runs a script only if all its keys are in one hash slot -
    the archive protocol and every guarded write, checked on each call."""
    from redis.crc import key_slot
    real = r.eval
    calls = []

    async def checked(script, numkeys, *args):
        keys = [k if isinstance(k, bytes) else str(k).encode() for k in args[:numkeys]]
        slots = {key_slot(k) for k in keys}
        assert len(slots) <= 1, (script[:80], keys)
        calls.append(len(keys))
        return await real(script, numkeys, *args)
    monkeypatch.setattr(r, "eval", checked)
    await purged(r, archive, "workflow-slots-1")
    await late_writers(r, "workflow-slots-1")
    await committed(r, archive, "workflow-slots-2")
    await P.recover(r, archive)
    assert len(calls) > 30                           # the protocol and the late writers ran through it
