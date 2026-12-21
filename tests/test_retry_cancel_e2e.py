"""Cancel during a retry delay, through `gleitzeit serve` in the isolated stack.

A structured model decision's model step fails transiently, waits for its retry, and is cancelled
meanwhile. When the retry timer falls due, the TimerWorker records `timer:fired`; on a run that is
already finished it drops the retry (workers/timer_worker.py, `_handle_retry_timer`), and on a run
that is still active the requeue script decides. Either way the cancelled step is not delivered
again and the provider receives no second request.

Two cases, the same instrumentation:
- active run: a bounded independent task keeps the run active past the retry's due time;
- finished run: cancelling the only model step finishes the run before the due time.
At the retry's due time and again after cleanup each case records: the run's status, the step's
status, whether the timer's metadata is still there, the step's `timer:fired` events, the step's
entries in the ready stream (deliveries), its attempts, and the provider requests that carry this
case's own tag. Every run a case submits is settled on every exit.
"""

import asyncio
import json
import time
import uuid

import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.sharding import default_sharding as sh

from model_fakes import generate_reply
from test_model_decision_e2e import ollama, CHOICE  # noqa: F401 - the synthetic model on localhost:11434

pytestmark = pytest.mark.api

FINAL = ("completed", "failed", "cancelled")
DELAY = 8                                  # the retry's delay, seconds
KEEP_ALIVE = DELAY + 16                    # the independent task's bounded run, seconds


@gz.task(timeout=60)
def keep_alive(seconds):
    import time as _time
    _time.sleep(seconds)
    return {"slept": seconds}


def _flow(tag, alive):
    @gz.workflow
    def flow():
        gz.model_decision("ollama:qwen-synthetic:1b", f"Retry me. Case {tag}.", CHOICE, name="d",
                          retry={"max_attempts": 3, "delay": DELAY, "backoff": "fixed", "jitter": False})
        if alive:
            keep_alive(KEEP_ALIVE, name="alive")
    return flow


def _text(v):
    return v.decode() if isinstance(v, bytes) else v


async def _snapshot(r, c, run_id, task_id, mine):
    task = {_text(k): _text(v) for k, v in (await r.hgetall(sh.get_task_key(task_id, run_id).encode())).items()}
    shard = sh.get_shard(run_id)
    fired = [e for _, e in await r.xrange(f"{{shard:{shard}}}:events:{run_id}".encode())
             if _text(e.get(b"event_type")) == "timer:fired" and _text(e.get(b"task_id")) == task_id]
    ready = [(_text(i), {_text(k): _text(v) for k, v in e.items() if k != b"task"})
             for i, e in await r.xrange(sh.get_stream_key("task:ready", run_id).encode())
             if _text(e.get(b"task_id")) == task_id and _text(e.get(b"workflow_id")) == run_id]
    return {
        "run": (await c.get_workflow_status(run_id)).status,
        "step": task.get("status"),
        "attempts": task.get("attempts"),
        "timer_metadata": bool(await r.exists(sh.get_timer_key("metadata", run_id, task_id).encode())),
        "timer_fired_events": len(fired),
        "ready_entries": len(ready),
        "ready_ids": [i for i, _ in ready],
        "own_requests": len(mine()),
    }


async def _settle(run_ids, timeout=90):
    open_runs = []
    async with GleitzeitClient(API_URL) as c:
        for run_id in run_ids:
            try:
                if (await c.get_workflow_status(run_id)).status not in FINAL:
                    await c.cancel_workflow(run_id)
            except Exception as e:                       # noqa: BLE001
                print("SETTLE could not cancel", run_id, e)
        deadline = time.monotonic() + timeout
        for run_id in run_ids:
            while True:
                try:
                    if (await c.get_workflow_status(run_id)).status in FINAL:
                        break
                except Exception:                        # noqa: BLE001
                    pass
                if time.monotonic() > deadline:
                    open_runs.append(run_id)
                    break
                await asyncio.sleep(0.5)
    return open_runs


async def _scenario(alive, mine, tag, runs, log):
    r = aioredis.from_url(REDIS_URL)
    try:
        async with GleitzeitClient(API_URL) as c:
            run_id = runs["run"] = (await c.submit_workflow(_flow(tag, alive).to_dict())).workflow_id
            deadline = time.monotonic() + 60
            step = None
            while time.monotonic() < deadline:            # listed, failed once, waiting for its retry
                tasks = [t if isinstance(t, dict) else t.__dict__ for t in await c.get_workflow_tasks(run_id)]
                step = next((t for t in tasks if t.get("name") == "d_model"), None)
                if step and len(mine()) >= 1:
                    h = await r.hmget(sh.get_task_key(step["task_id"], run_id).encode(), b"status", b"timer_type")
                    if h == [b"scheduled", b"retry"]:
                        break
                await asyncio.sleep(0.2)
            else:
                raise AssertionError(f"the model step never waited for its retry: {step}")
            task_id = runs["step"] = step["task_id"]
            wake = await r.hget(sh.get_timer_key("metadata", run_id, task_id).encode(), b"wake_time")
            log["wake_in_s"] = round(float(wake) - time.time(), 1) if wake else None
            log["before_cancel"] = await _snapshot(r, c, run_id, task_id, mine)
            log["cancel_answer"] = await c.cancel_task(task_id, run_id)
            log["after_cancel"] = await _snapshot(r, c, run_id, task_id, mine)
            # at the retry's due time: the TimerWorker scans every second
            if wake:
                await asyncio.sleep(max(0.0, float(wake) - time.time()) + 3)
            log["at_due_time"] = await _snapshot(r, c, run_id, task_id, mine)
            await asyncio.sleep(6)                         # a delivered retry would have asked by now
            log["after_due_time"] = await _snapshot(r, c, run_id, task_id, mine)
    finally:
        await r.aclose()


def _run_case(ollama, alive):
    tag = uuid.uuid4().hex
    ollama.status = {1: 503}                               # the first request fails transiently
    ollama.queue("ollama", generate_reply(json.dumps({"choice": "stop", "resource": "bay-3"})))

    def mine():
        return [q for q in ollama.inference() if tag in json.dumps(q.get("body"))]

    runs, log = {}, {}
    try:
        asyncio.run(_scenario(alive, mine, tag, runs, log))
    finally:
        log["open_runs"] = asyncio.run(_settle([runs["run"]] if "run" in runs else []))
        if "step" in runs:
            async def after():
                r = aioredis.from_url(REDIS_URL)
                try:
                    async with GleitzeitClient(API_URL) as c:
                        await asyncio.sleep(2)
                        return await _snapshot(r, c, runs["run"], runs["step"], mine)
                finally:
                    await r.aclose()
            log["after_cleanup"] = asyncio.run(after())
        print("RETRY", "live" if alive else "finished", json.dumps({"runs": runs, "log": log}, default=str))
    assert not log["open_runs"], f"the run did not settle: {log['open_runs']}"
    first = ollama.inference()[0]
    assert tag in json.dumps(first.get("body")), "the failing first request was another case's"
    return log


def test_on_an_active_run_a_cancelled_step_waiting_for_its_retry_is_not_delivered_again(ollama):
    log = _run_case(ollama, alive=True)
    at = log["at_due_time"]
    assert log["after_cancel"]["step"] == "cancelled"
    assert at["run"] not in FINAL, "the run was not active at the retry's due time: the case proves nothing"
    assert at["timer_fired_events"] >= 1, "the retry timer never fired"
    assert log["after_due_time"]["ready_entries"] == log["after_cancel"]["ready_entries"], \
        "the cancelled step was delivered to the ready stream again"
    assert log["after_due_time"]["step"] == "cancelled"
    assert log["after_cleanup"]["own_requests"] == 1, "a cancelled model step made another provider request"


def test_on_a_finished_run_the_fired_retry_is_dropped(ollama):
    log = _run_case(ollama, alive=False)
    at = log["at_due_time"]
    assert log["after_cancel"]["step"] == "cancelled"
    assert at["run"] in FINAL
    assert at["timer_fired_events"] >= 1, "the retry timer never fired"
    assert log["after_due_time"]["ready_entries"] == log["after_cancel"]["ready_entries"]
    assert log["after_cleanup"]["own_requests"] == 1
