"""Every write position of the run-writing Lua scripts (criterion C4, beyond the
archival ones in test_fault_injection.py): a failure injected right after the
write (tests/fault_injection.py), then the same message delivered again - as
Redis streams do for a message whose handling failed - must leave the state a
clean run leaves. Driven through the workers' real handlers."""

import json
from unittest.mock import AsyncMock, patch

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL, open_run
from fault_injection import redelivery_equivalent
from gleitzeit.core.models import TaskResult, TaskStatus
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers import dependency_worker as dw
from gleitzeit.workers.base import WorkerConfig

pytestmark = pytest.mark.redis
WF = "workflow-fi-runs"


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def quiet(worker):
    worker.event_store = AsyncMock()
    for name in ("log_worker_debug", "log_worker_info", "log_worker_error", "log_worker_warning"):
        setattr(worker, name, AsyncMock())
    return worker


def dependency_worker(r):
    w = quiet(dw.DependencyWorker(WorkerConfig(worker_type="dependency", worker_id="dep-fi", consumer_group="g")))
    w.redis = r
    return w


async def submitted(r, tasks):
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    loader = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="t", consumer_group="t",
                                                 batch_size=1))
    workflow = await loader.transform_workflow({"name": "fi", "tasks": tasks}, WF)
    await open_run(r, WF, status="submitted")
    await dependency_worker(r).handle_workflow_submission(WF, {"workflow": json.dumps(workflow)})
    return {t["key"]: t["id"] for t in workflow["tasks"]}


def py(name, deps=(), **extra):
    return {"name": name, "type": "python", "depends_on": list(deps), "params": {"code": "result = 1"}, **extra}


CHAIN = [py("a"), py("b", ["a"]), {**py("m", ["a"]), "map": [1, 2],
                                    "params": {"code": "result = 1", "inputs": {"item": "${item}"}}}]


def no_ids(state):
    """Task ids of map instances are random per run: compare by everything else."""
    import re
    text = repr(sorted(state.items(), key=lambda kv: kv[0]))
    return re.sub(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}".decode(), "<id>", text)


COUNTERS_OPEN = pytest.mark.xfail(strict=True, reason=(
    "C4 open (owner decision): the run's bookkeeping marks a task as counted (a set) and updates its "
    "counters in separate writes; a failure between them is not repaired by delivering the message again. "
    "A failure after the first write needs a wrongly typed key (refused first: "
    "test_a_wrongly_typed_key_is_refused_before_any_write) or a Redis fault - Redis checks memory only "
    "before a script's first write."))


@pytest.mark.parametrize("script", [pytest.param("_COUNT_COMPLETION", marks=COUNTERS_OPEN),
                                    pytest.param("_CLAIM_AND_SEND", marks=COUNTERS_OPEN), "_GUARD_TAKE"])
async def test_a_completion_delivered_again(r, script):
    ids = {}

    async def setup():
        ids.update(await submitted(r, CHAIN))
        await r.hset(sh.get_task_key(ids["a"], WF), mapping={"status": "completed", "result": "1"})

    async def completion():
        await dependency_worker(r).handle_task_completion(WF, {"task_id": ids["a"], "result": "1"})
    assert await redelivery_equivalent(r, getattr(dw, script), setup, completion) >= 1


@COUNTERS_OPEN
async def test_a_failure_delivered_again(r):
    ids = {}

    async def setup():
        ids.update(await submitted(r, [py("a"), py("b", ["a"])]))
        await r.hset(sh.get_task_key(ids["a"], WF), mapping={"status": "failed", "error": "x"})
        await r.sadd(sh.get_workflow_key("tasks:failed", WF), ids["a"])

    async def failure():
        await dependency_worker(r).handle_task_failure(WF, {"task_id": ids["a"]})
    for script in ("_COUNT_FAILURE", "_RESOLVE"):
        assert await redelivery_equivalent(r, getattr(dw, script), setup, failure) >= 1, script


@COUNTERS_OPEN
async def test_a_cancel_delivered_again(r):
    ids = {}

    async def setup():
        ids.update(await submitted(r, [py("a"), py("b", ["a"])]))
        await r.hset(sh.get_task_key(ids["a"], WF), "status", "cancelled")

    async def cancel():
        await dependency_worker(r).handle_task_cancellation(WF, {"task_id": ids["a"], "reason": "user"})
    assert await redelivery_equivalent(r, dw._CANCEL, setup, cancel) >= 1


async def test_a_status_transition_done_again(r):
    async def setup():
        await submitted(r, [{"name": "s", "type": "timer", "params": {"duration": 60}}])

    async def transition():
        await dependency_worker(r).check_workflow_status_transition(WF)
    await redelivery_equivalent(r, dw._TRANSITION, setup, transition)


@COUNTERS_OPEN
async def test_a_map_expansion_committed_again(r):
    from gleitzeit.core import commits
    ids = {}

    async def setup():
        ids.update(await submitted(r, CHAIN))
        await r.hset(sh.get_task_key(ids["a"], WF), mapping={"status": "completed", "result": "1"})

    async def completion():
        await dependency_worker(r).handle_task_completion(WF, {"task_id": ids["a"], "result": "1"})
    assert await redelivery_equivalent(r, commits._COMMIT_LUA, setup, completion) >= 1


# ---------------------------------------------------------------- the task, retry, timer and signal workers

def task_worker(r):
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
    with patch("gleitzeit.workers.task_execution_worker.load_config") as cfg:
        cfg.return_value = {"handlers": {}}
        w = quiet(TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="te-fi", consumer_group="g")))
    w.redis = r
    return w


async def test_a_result_reported_again(r):
    from gleitzeit.workers import task_execution_worker as tew

    async def setup():
        await open_run(r, WF)
        await r.hset(sh.get_task_key("t1", WF), "status", "running")

    async def complete():
        await task_worker(r).emit_task_completed("t1", WF, TaskResult(task_id="t1", status=TaskStatus.COMPLETED,
                                                                         result={"v": 1}))

    async def delivered_again():
        """The task's message, delivered again because its handling failed: a
        task already completed is not run again, its completion is sent again."""
        await task_worker(r).process_message(sh.get_stream_key("task:ready", WF), "1-0", {
            "task_id": "t1", "workflow_id": WF, "task": json.dumps({"id": "t1", "name": "t1",
                                                                  "method": "python/execute"})})
    def announced(state):
        """A completion announced again (redelivered: 1, without the worker's
        details) is the same announcement to its consumer: task and result."""
        from fault_injection import _normal
        state = dict(state)
        for key, (kind, value) in list(state.items()):
            if b"task:completed" in key:
                state[key] = (kind, sorted({tuple(x for x in e if x[0] in (b"task_id", b"result", b"workflow_id"))
                                            for e in value}))
        return _normal(state)
    await redelivery_equivalent(r, tew._COMPLETE, setup, complete, again=delivered_again, normalize=announced)


async def test_a_wait_registered_again(r):
    from gleitzeit.workers import task_execution_worker as tew

    async def setup():
        await open_run(r, WF)
        await r.hset(sh.get_task_key("t1", WF), "status", "running")

    async def register():
        await task_worker(r).emit_task_waiting("t1", WF, TaskResult(
            task_id="t1", status=TaskStatus.WAITING, metadata={"signal_type": "wait", "signal_names": ["go", "stop"]}))
    await redelivery_equivalent(r, tew._REGISTER_WAIT, setup, register)


async def test_an_attempt_started_again(r):
    from gleitzeit.core import task_record

    async def setup():
        await open_run(r, WF)
        await task_record.start_attempt(r, WF, "t1", "w", "e-1")              # an earlier attempt, running

    async def start():
        await task_record.start_attempt(r, WF, "t1", "w", "e-2")
    await redelivery_equivalent(r, task_record._START_ATTEMPT, setup, start)


def retry_worker(r):
    from gleitzeit.core.stateless_retry_service import StatelessRetryService
    from gleitzeit.workers.retry_worker import RetryWorker
    w = quiet(RetryWorker(WorkerConfig(worker_type="retry", worker_id="retry-fi", consumer_group="g")))
    w.redis, w.retry_service = r, StatelessRetryService(r, {})
    return w


async def test_a_retry_scheduled_again(r):
    from gleitzeit.workers import retry_worker as rw

    async def setup():
        await open_run(r, WF)
        await r.hset(sh.get_task_key("t1", WF), mapping={"status": "failed", "retry_count": 0})

    async def schedule():
        await retry_worker(r)._schedule_retry("t1", WF, 30.0, 1, "boom", execution_id="e-1")
    await redelivery_equivalent(r, rw._SCHEDULE_RETRY, setup, schedule)


async def test_a_permanent_failure_marked_again(r):
    from gleitzeit.core.stateless_retry_service import RetryDecision
    from gleitzeit.workers import retry_worker as rw

    async def setup():
        await open_run(r, WF)
        await r.hset(sh.get_task_key("t1", WF), "status", "running")

    async def fail():
        await retry_worker(r)._mark_permanently_failed("t1", WF, "boom", RetryDecision.PERMANENT_FAILURE, {})
    await redelivery_equivalent(r, rw._FAIL_FOR_GOOD, setup, fail)


async def test_a_retry_timer_fired_again(r):
    from gleitzeit.workers import timer_worker as tw
    from gleitzeit.workers.timer_worker import TimerWorker

    async def setup():
        await open_run(r, WF)
        await r.hset(sh.get_task_key("t1", WF), "status", "scheduled")

    async def fire():
        w = quiet(TimerWorker(WorkerConfig(worker_type="timer", worker_id="timer-fi", consumer_group="g")))
        w.redis = r
        await w._handle_retry_timer(WF, "t1", {"task_payload": json.dumps({"id": "t1"})})
    await redelivery_equivalent(r, tw._REQUEUE_RETRY, setup, fire)


async def test_a_signal_delivered_again(r):
    from gleitzeit.workers import signal_worker as sw
    from gleitzeit.core import signals

    async def setup():
        await open_run(r, WF)
        for task, kind in (("t1", "wait"), ("t2", "wait_all")):
            await r.hset(sh.get_task_key(task, WF), "status", "running")
            await task_worker(r).emit_task_waiting(task, WF, TaskResult(
                task_id=task, status=TaskStatus.WAITING,
                metadata={"signal_type": kind, "signal_names": ["go"] if kind == "wait" else ["go", "stop"]}))
        await signals.deliver(r, WF, "go", {"x": 1})

    async def deliver():
        w = quiet(sw.SignalWorker(WorkerConfig(worker_type="signal", worker_id="sig-fi", consumer_group="g")))
        w.redis = r
        await w._process_workflow_signals()
    await redelivery_equivalent(r, sw._DELIVER, setup, deliver)


async def test_a_signal_timeout_handled_again(r):
    from gleitzeit.workers import signal_worker as sw
    import asyncio

    async def setup():
        await open_run(r, WF)
        await r.hset(sh.get_task_key("t1", WF), "status", "running")
        await task_worker(r).emit_task_waiting("t1", WF, TaskResult(
            task_id="t1", status=TaskStatus.WAITING, metadata={"signal_type": "wait", "signal_names": ["go", "x"],
                                                               "timeout": 0.01}))
        await asyncio.sleep(0.02)

    async def time_out():
        w = quiet(sw.SignalWorker(WorkerConfig(worker_type="signal", worker_id="sig-fi", consumer_group="g")))
        w.redis = r
        await w._check_signal_timeouts()
    await redelivery_equivalent(r, sw._TIME_OUT, setup, time_out)


async def test_a_signal_sent_again(r):
    from gleitzeit.core import signals

    async def setup():
        await open_run(r, WF)

    async def send():
        await signals.deliver(r, WF, "go", {"x": 1}, once="sender:t1")
    await redelivery_equivalent(r, signals._DELIVER_ONCE, setup, send)


@pytest.mark.parametrize("script,keys", [
    ("_COUNT_COMPLETION", 3), ("_COUNT_FAILURE", 6), ("_CANCEL", 5), ("_RESOLVE", 3),
    ("_CLAIM_AND_SEND", 3), ("_CLAIM_AND_REUSE", 4), ("_GUARD_TAKE", 3)])
async def test_a_wrongly_typed_key_is_refused_before_any_write(r, script, keys):
    """The realistic cause of a script failing after its first write is a key of
    the wrong type; these scripts check every key they write first (C2, C4)."""
    await open_run(r, WF)
    names = [f"{{shard:6}}:fi:k{i}" for i in range(keys)]
    state_at = {"_COUNT_COMPLETION": 1, "_CLAIM_AND_SEND": 1, "_CLAIM_AND_REUSE": 1,
                "_COUNT_FAILURE": 2, "_CANCEL": 2, "_RESOLVE": 2, "_GUARD_TAKE": 2}[script]
    names[state_at] = sh.get_workflow_key("state", WF)
    target = names[0]
    await r.set(target, "a string, not a set")
    before = {k: await r.dump(k) for k in await r.keys("*")}
    with pytest.raises(Exception, match="WRONGTYPE"):
        await r.eval(getattr(dw, script), keys, *names, "t1", "running_tasks", "x", "y", "z", "w")
    assert {k: await r.dump(k) for k in await r.keys("*")} == before


@COUNTERS_OPEN
async def test_a_reuse_claimed_again(r):
    """A replay's reused task: claimed (the running set), counted, completed
    and announced in one script - the same marker-then-counters shape as
    _CLAIM_AND_SEND, so the same open gap. Called again with the same arguments."""
    from gleitzeit.workers import dependency_worker as dw_module
    task = "task-reuse-1"

    async def setup():
        await open_run(r, WF, status="running")
        await r.hset(sh.get_workflow_key("state", WF), mapping={"pending_tasks": 2, "dispatched_python": 0})

    async def claim():
        await r.eval(dw_module._CLAIM_AND_REUSE, 4, sh.get_workflow_key("tasks:running", WF),
                     sh.get_workflow_key("state", WF), sh.get_task_key(task, WF),
                     sh.get_stream_key("task:completed", WF), task, "dispatched_python", 2,
                     "status", "completed", "result", "1", "workflow_id", WF, "task_id", task, "result", "1")
    assert await redelivery_equivalent(r, dw_module._CLAIM_AND_REUSE, setup, claim) >= 1
