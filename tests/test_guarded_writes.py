"""Status writes that decide and write in one step (audit 0.5.6, group 2).

Messages are handled concurrently and delivered at least once: a check in one
Redis round trip and the write it guards in another let a second copy of a
task, a cancel or a redelivery come in between. Each decision below is one
Lua script; the tests play the interleavings the audit found, in both orders.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB, open_run
from gleitzeit.core import task_record
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.statuses import TASK_FINAL
from gleitzeit.core.workflow_state import TERMINAL_WORKFLOW_STATUSES
from gleitzeit.workers import dependency_worker as dw
from gleitzeit.workers.task_execution_worker import _COMPLETE, _START

pytestmark = pytest.mark.redis
WF = "workflow-guarded-1"
FINAL = ",".join(sorted(TERMINAL_WORKFLOW_STATUSES)).encode()


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await client.flushdb()
    await open_run(client, WF)                       # the run its tasks belong to (core/run_guard.py)
    yield client
    await client.flushdb()
    await client.aclose()


def wkey(name):
    return sh.get_workflow_key(name, WF).encode()


def tkey(task_id):
    return sh.get_task_key(task_id, WF).encode()


async def status(r, task_id):
    return (await r.hget(tkey(task_id), b"status") or b"").decode()


# --------------------------------------------------------------------------- E2: running

async def test_a_task_is_marked_running_only_if_it_did_not_finish_meanwhile(r):
    """E2: a second copy marked the task running after the first had completed:
    its result was overwritten and announced twice; a cancel was lost."""
    for before in ("completed", "cancelled"):
        await r.hset(tkey(before), b"status", before.encode())
        assert (await r.eval(_START, 2, tkey(before), wkey("state"), b"status", b"running")) == before.encode()
        assert await status(r, before) == before
    await r.hset(tkey("open"), b"status", b"pending")
    assert (await r.eval(_START, 2, tkey("open"), wkey("state"), b"status", b"running", b"worker_id", b"w")) == b""
    assert await status(r, "open") == "running"


async def test_a_result_never_overwrites_a_completion_or_a_cancel(r):
    stream = sh.get_stream_key("task:completed", WF).encode()
    for before in ("completed", "cancelled"):
        await r.hset(tkey(before), mapping={b"status": before.encode(), b"result": b"first"})
        written = await r.eval(_COMPLETE, 3, tkey(before), stream, wkey("state"), b"", 2, b"status", b"completed",
                               b"result", b"second", b"task_id", before.encode())
        assert written == 0 and await r.hget(tkey(before), b"result") == b"first"
    assert await r.xlen(stream) == 0                              # announced nothing


# --------------------------------------------------------------------------- C2: cancel vs completion

async def cancel(r, task_id):
    outcomes = sorted(TASK_FINAL - {"cancelled"})
    out = await r.eval(dw._CANCEL, 5 + len(outcomes),
                       wkey("tasks:cancelled"), tkey(task_id), wkey("state"), wkey("tasks:running"),
                       wkey("tasks:failure_counted"), *[wkey(f"tasks:{o}") for o in outcomes],
                       task_id.encode(), b"test", b"now", WF.encode(), b"running_tasks", FINAL,
                       *[o.encode() for o in outcomes])
    return out.decode()


async def complete(r, task_id):
    return await r.eval(dw._COUNT_COMPLETION, 3, wkey("tasks:completed"), wkey("state"), wkey("tasks:cancelled"),
                        task_id.encode(), b"running_tasks", *[s.encode() for s in TERMINAL_WORKFLOW_STATUSES])


async def counters(r):
    state = await r.hgetall(wkey("state"))
    return {k.decode(): int(v) for k, v in state.items() if k.endswith(b"_tasks")}


async def test_cancel_and_completion_count_a_task_once_in_either_order(r):
    """C2: each checked the other's set in its own round trip - a task ended up
    in both, counted twice, and its run finished while a task still ran."""
    await r.hset(wkey("state"), mapping={b"status": b"running", b"running_tasks": 2, b"pending_tasks": 0,
                                         b"completed_tasks": 0, b"cancelled_tasks": 0})
    await r.sadd(wkey("tasks:running"), b"a", b"b")

    assert await complete(r, "a") == 1                          # completion first
    assert await cancel(r, "a") == "was:completed"              # the cancel comes too late
    assert await status(r, "a") == "completed"

    assert await cancel(r, "b") == "counted"                    # cancel first
    assert await complete(r, "b") == -2                         # the completion comes too late

    assert await counters(r) == {"running_tasks": 0, "pending_tasks": 0, "completed_tasks": 1, "cancelled_tasks": 1}
    assert not await r.smembers(wkey("tasks:completed")) & await r.smembers(wkey("tasks:cancelled"))


async def test_a_redelivered_cancel_is_counted_once_and_decided_again(r):
    """C3: "processed" was marked before the counters - a crash in between and
    the redelivery was skipped: never counted, the run hung."""
    await r.hset(wkey("state"), mapping={b"status": b"running", b"pending_tasks": 1, b"cancelled_tasks": 0})
    assert await cancel(r, "c") == "counted"
    assert await cancel(r, "c") == "again"                      # the redelivery: counters untouched
    assert await counters(r) == {"pending_tasks": 0, "cancelled_tasks": 1}
    await r.hset(wkey("state"), b"status", b"cancelled")
    assert await cancel(r, "d") == "finished"                   # a finished run: marked only
    assert await counters(r) == {"pending_tasks": 0, "cancelled_tasks": 1}


# --------------------------------------------------------------------------- C3 / E3: failure

async def count_failure(r, task_id):
    return await r.eval(dw._COUNT_FAILURE, 6, wkey("tasks:cancelled"), wkey("tasks:failure_counted"),
                        wkey("state"), wkey("tasks:failed"), tkey(task_id), wkey("tasks:completed"),
                        task_id.encode(), b"running_tasks", FINAL)


async def test_a_failure_is_counted_once_with_its_counters(r):
    await r.hset(wkey("state"), mapping={b"status": b"running", b"running_tasks": 3, b"failed_tasks": 0})
    await r.hset(tkey("f"), b"status", b"failed")               # what the RetryWorker wrote with it
    assert await count_failure(r, "f") == 1
    assert await count_failure(r, "f") == 0                     # redelivered: decided again, not counted
    assert await counters(r) == {"running_tasks": 2, "failed_tasks": 1}
    assert await r.sismember(wkey("tasks:failed"), b"f")

    await r.sadd(wkey("tasks:cancelled"), b"x")                 # cancelled first: the cancel stands
    await r.sadd(wkey("tasks:failed"), b"x")
    assert await count_failure(r, "x") == -2
    assert await status(r, "x") == "cancelled" and not await r.sismember(wkey("tasks:failed"), b"x")

    await r.sadd(wkey("tasks:completed"), b"y")                 # E3: completed - the completion stands
    await r.sadd(wkey("tasks:failed"), b"y")
    assert await count_failure(r, "y") == -3
    assert not await r.sismember(wkey("tasks:failed"), b"y")
    assert await counters(r) == {"running_tasks": 2, "failed_tasks": 1}


async def test_a_failure_announced_before_a_retry_is_not_counted_after_it(r):
    """retry_workflow resets the failed tasks to pending; a failure of one of
    them announced before (task:permanently_failed) but handled after it was
    counted and failed the retried run at once (found 2026-12-11)."""
    await r.hset(wkey("state"), mapping={b"status": b"running", b"running_tasks": 1, b"failed_tasks": 0})
    await r.hset(tkey("b"), b"status", b"pending")              # reset by the resume
    assert await count_failure(r, "b") == -4
    assert await counters(r) == {"running_tasks": 1, "failed_tasks": 0}
    assert not await r.sismember(wkey("tasks:failure_counted"), b"b")

    worker = SimpleNamespace(redis=r, _absorbed=AsyncMock(return_value=True))
    await dw.DependencyWorker.handle_task_failure(worker, WF, {"task_id": "b"})   # stops before anything
    assert not await r.sismember(wkey(dw.run_progress.ABSORBED), b"b")
    assert await r.hget(wkey("state"), b"status") == b"running"


async def test_a_late_failure_does_not_fail_a_completed_task(r):
    """E3: with its run finished, a late failure of the other copy was marked
    unconditionally - the completed task became failed."""
    from gleitzeit.workers.retry_worker import RetryWorker, RetryDecision
    worker = SimpleNamespace(redis=r, retry_service=AsyncMock(), event_store=AsyncMock())
    for before in ("completed", "cancelled"):
        await r.hset(tkey(before), mapping={b"status": before.encode(), b"result": b"ok"})
        await RetryWorker._mark_permanently_failed(worker, before, WF, "late", RetryDecision.SKIP, {})
        assert await status(r, before) == before
    await r.hset(tkey("open"), b"status", b"running")
    await RetryWorker._mark_permanently_failed(worker, "open", WF, "boom", RetryDecision.SKIP, {})
    assert await status(r, "open") == "failed" and await r.sismember(wkey("tasks:failed"), b"open")
    assert await r.xlen(sh.get_stream_key("task:permanently_failed", WF).encode()) == 1   # only that one


async def test_skipped_and_blocked_are_recorded_once_with_their_counters(r):
    await r.hset(wkey("state"), mapping={b"pending_tasks": 2, b"skipped_tasks": 0})
    worker = SimpleNamespace(redis=r)
    assert await dw.DependencyWorker._mark_resolved(worker, WF, "s", "skipped", "a validation")
    assert not await dw.DependencyWorker._mark_resolved(worker, WF, "s", "skipped", "a validation")
    assert await counters(r) == {"pending_tasks": 1, "skipped_tasks": 1}
    assert await r.hget(tkey("s"), b"skipped_reason") == b"a validation"


# --------------------------------------------------------------------------- C4: run status

async def test_a_run_status_is_written_only_while_the_run_is_active(r):
    await r.hset(wkey("state"), b"status", b"cancelled")
    assert not await r.eval(dw._SET_IF_ACTIVE, 1, wkey("state"), FINAL, b"status", b"failed")
    assert await r.hget(wkey("state"), b"status") == b"cancelled"
    await r.hset(wkey("state"), b"status", b"running")
    assert await r.eval(dw._SET_IF_ACTIVE, 1, wkey("state"), FINAL, b"status", b"failed")


async def test_reconciliation_leaves_a_run_that_changed_since_it_was_checked(r):
    """C4: reconciliation wrote the status it decided on without checking the
    run was still running - a finished run became "waiting" forever."""
    from gleitzeit.workers.base import WorkerConfig
    from gleitzeit.workers.reconciliation_worker import WorkflowReconciliationWorker
    worker = WorkflowReconciliationWorker(WorkerConfig(worker_type="reconciliation", worker_id="rec-g",
                                                       consumer_group="g"))
    worker.redis = r
    shard = sh.get_shard(WF)
    for mark in (worker.mark_workflow_waiting, worker.mark_workflow_scheduled,
                 lambda w, s: worker.mark_workflow_completed(w, s, "completed"),
                 lambda w, s: worker.mark_workflow_failed(w, s, "stalled")):
        await r.hset(wkey("state"), b"status", b"cancelled")
        await mark(WF, shard)
        assert await r.hget(wkey("state"), b"status") == b"cancelled"
    assert await r.xlen(sh.get_stream_key("workflow:completed", WF).encode()) == 0
    await r.hset(wkey("state"), b"status", b"running")
    await worker.mark_workflow_waiting(WF, shard)
    assert await r.hget(wkey("state"), b"status") == b"waiting"


# --------------------------------------------------------------------------- E5: attempts

async def test_overlapping_attempts_each_record_their_own_outcome(r):
    """E5: start/note/finish acted on the last entry - with two copies
    overlapping, A's completion was written into B's entry (B's worker, B's
    input fingerprint), and the seal was built on that."""
    import asyncio

    async def copy(execution_id, worker_id, go, outcome):
        await task_record.start_attempt(r, WF, "t", worker_id, execution_id, input_fingerprint=f"fp-{execution_id}")
        await go.wait()
        await task_record.note_attempt(r, WF, "t", files=[execution_id])
        await task_record.finish_attempt(r, WF, "t", outcome)

    go_a, go_b = asyncio.Event(), asyncio.Event()
    a = asyncio.create_task(copy("exec-a", "w-a", go_a, "completed"))
    await asyncio.sleep(0.05)
    b = asyncio.create_task(copy("exec-b", "w-b", go_b, "failed"))       # B starts: A counts as interrupted
    await asyncio.sleep(0.05)
    go_a.set()
    await a                                                              # A still finishes - and says so
    attempts = await task_record.get_attempts(r, WF, "t")
    assert [(x["execution_id"], x["status"]) for x in attempts] == [("exec-a", "completed"), ("exec-b", "running")]
    assert attempts[0]["worker_id"] == "w-a" and attempts[0]["files"] == ["exec-a"]
    go_b.set()
    await b
    attempts = await task_record.get_attempts(r, WF, "t")
    assert [(x["attempt"], x["execution_id"], x["status"], x["input_fingerprint"]) for x in attempts] == [
        (1, "exec-a", "completed", "fp-exec-a"), (2, "exec-b", "failed", "fp-exec-b")]

    await task_record.discard_attempt(r, WF, "t", "not counted", execution_id="exec-a")
    assert (await task_record.get_attempts(r, WF, "t"))[0]["status"] == "discarded"
    await task_record.finish_attempt(r, WF, "t", "lost", execution_id="exec-b")    # finished: stays
    assert (await task_record.get_attempts(r, WF, "t"))[1]["status"] == "failed"


# --------------------------------------------------------------------------- V4, V6: sealing

async def test_a_run_is_not_settled_while_an_attempt_still_runs(r):
    """V4: a task cancelled while its handler runs is final at once; the run
    was sealed before the attempt was closed - that closing looked like a change."""
    from gleitzeit.core import evidence, run_graph
    await r.hset(wkey("state"), b"status", b"cancelled")
    await run_graph.index_tasks(r, WF, ["t"])
    await r.hset(tkey("t"), b"status", b"cancelled")
    await task_record.start_attempt(r, WF, "t", "w", "exec-1")
    assert not await evidence._settled(r, WF)
    await task_record.finish_attempt(r, WF, "t", "cancelled", execution_id="exec-1")
    assert await evidence._settled(r, WF)


def test_values_beyond_canonical_json_still_get_a_digest():
    """V6: an integer beyond any double, or a lone surrogate, raised past the
    fallback - the run could never be sealed and stayed in Redis."""
    from gleitzeit.core import evidence
    for value in (10 ** 400, {"text": "\ud800"}):
        assert evidence.value_digest(value).startswith("json-sha256:")


async def test_a_map_over_the_commit_limit_fails_and_says_why(r, monkeypatch):
    """A4: the history's commit limit raised past the expansion - retried until
    dead-lettered, the map stayed `mapping` with no error naming the limit."""
    from gleitzeit.core import commits
    failed = {}

    async def at_the_limit(*args, **kwargs):
        raise ValueError("the workflow has 200 versions already (limit 200)")

    async def head(*args, **kwargs):
        return "sha256:" + "0" * 64

    async def fail_collector(workflow_id, collector_id, error):
        failed[collector_id] = error
    monkeypatch.setattr(commits, "commit_nodes", at_the_limit)
    monkeypatch.setattr(commits, "ensure_definition_commit", head)
    worker = SimpleNamespace(redis=r, _fail_collector=fail_collector, COMMIT_ATTEMPTS=100)
    out = await dw.DependencyWorker._commit_instances(worker, WF, "each", [{"id": "each[0]"}],
                                                      {"kind": "map", "task": "each"})
    assert out == ([], []) and "limit 200" in failed["each"]


async def test_a_redelivered_failure_does_not_use_up_a_retry(r):
    """E8: the guard against a second retry held only while the first was
    still scheduled - redelivered after the retry had started, the same failure
    message counted one attempt more."""
    from gleitzeit.workers.retry_worker import RetryWorker
    worker = SimpleNamespace(redis=r)
    await r.hset(tkey("t"), mapping={b"status": b"failed", b"retry_count": b"0"})
    await RetryWorker._schedule_retry(worker, "t", WF, 0.0, 1, "boom", message_id="1-0")
    assert await r.hget(tkey("t"), b"retry_count") == b"1"
    await r.hset(tkey("t"), b"status", b"running")              # the retry runs; the timer is gone
    await r.delete(sh.get_timer_key("metadata", WF, "t").encode())
    await RetryWorker._schedule_retry(worker, "t", WF, 0.0, 2, "boom", message_id="1-0")   # redelivered
    assert await r.hget(tkey("t"), b"retry_count") == b"1" and await status(r, "t") == "running"
    await RetryWorker._schedule_retry(worker, "t", WF, 0.0, 2, "boom again", message_id="2-0")  # its own failure
    assert await r.hget(tkey("t"), b"retry_count") == b"2"


# --------------------------------------------------------------------------- adversarial audit E01-E03

async def complete_attempt(r, task_id, execution_id):
    fields = {b"status": b"completed", b"result": b"1"}
    return await r.eval(_COMPLETE, 3, tkey(task_id), sh.get_stream_key("task:completed", WF).encode(), wkey("state"),
                        execution_id.encode(), len(fields), *[x for kv in fields.items() for x in kv],
                        b"task_id", task_id.encode())


async def test_a_result_of_an_attempt_handed_on_is_not_accepted(r):
    """E03: a worker frozen until its attempt was handed on, whose handler had
    finished meanwhile, completed the task with its stale result - the stop
    check runs only while a handler is still running."""
    await r.hset(tkey("t"), mapping={b"status": b"running", b"execution_id": b"new"})
    assert await complete_attempt(r, "t", "old") == -1                  # given away: nothing written
    assert await status(r, "t") == "running" and await r.hget(tkey("t"), b"result") is None
    await r.hset(tkey("u"), mapping={b"status": b"running", b"execution_id": b"e", b"lost_execution_id": b"e"})
    assert await complete_attempt(r, "u", "e") == -1                    # declared lost: its retry decides
    await r.hset(tkey("v"), mapping={b"status": b"running", b"execution_id": b"e"})
    assert await complete_attempt(r, "v", "e") == 1 and await status(r, "v") == "completed"


async def test_one_failed_attempt_uses_one_retry_and_a_stale_one_none(r):
    """E01: the reconciliation's lost report and the worker's own failure of the
    same attempt are two messages - two retries were used. E02: a failure of
    an attempt from before retry_workflow (the task pending again) scheduled a
    second run next to the one the resume started."""
    from gleitzeit.workers.retry_worker import RetryWorker
    worker = SimpleNamespace(redis=r)
    await r.hset(tkey("t"), mapping={b"status": b"running", b"retry_count": b"0", b"execution_id": b"a1"})
    await RetryWorker._schedule_retry(worker, "t", WF, 0.0, 1, "lost", message_id="1-0", execution_id="a1")
    await r.hset(tkey("t"), b"status", b"running")              # (the timer not fired yet in reality)
    await r.delete(sh.get_timer_key("metadata", WF, "t").encode())
    await RetryWorker._schedule_retry(worker, "t", WF, 0.0, 2, "boom", message_id="2-0", execution_id="a1")
    assert await r.hget(tkey("t"), b"retry_count") == b"1"      # one attempt, one retry

    await r.hset(tkey("p"), mapping={b"status": b"pending", b"retry_count": b"0", b"execution_id": b"old"})
    await RetryWorker._schedule_retry(worker, "p", WF, 0.0, 1, "stale", message_id="3-0", execution_id="old")
    assert await status(r, "p") == "pending" and await r.hget(tkey("p"), b"retry_count") == b"0"
