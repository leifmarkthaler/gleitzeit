"""Preconditions and pause evidence for the end-to-end pause tests (tests only).

A test that pauses a run must know two things at the moment it pauses: the task it is about has the state the
test is about (started and still running - the execution worker's `_START` wrote `running` - or waiting), and
the run can be paused (its status is one of core/pause.PAUSABLE). A run's status alone is not enough: a run can
read `running` before a loop's first step has been sent, and a pause then stops that step from starting. That a
started task's run is pausable is the dependency worker's ordering, tested deterministically in
tests/test_pause_window_a.py; the helper checks both anyway, so a test that pauses here does not depend on that
ordering. Dispatch, claim and time slept are not a start.

`until_pausable_with` waits, bounded, until both hold in one round (task read first, run second: a run never goes
back from pausable to `loaded`). After the one pause call, the evidence that the task finished *while paused* is
the field its writer sets - read at the pin:
- an executed task: `completed_at`, written by the execution worker with the completion
  (workers/task_execution_worker.py, emit_task_completed);
- a signal wait: `signal_received_at`, written by the signal worker when it completes the task
  (workers/signal_worker.py, _complete_waiting_task); it writes no `completed_at`.
The time must be strictly later than the run's `paused_at`, while the run is still paused; an equal time does
not establish order, a missing or unparseable one is a failure with its own message. Both writers and the pause
script run in the one stack, on one clock.

Every wait is bounded, each request inside it too (a slow request is reported as such, with the last
observation). `LAST[wf]` keeps the last observation of each run, so a failure - or a cancellation - can report
what was seen. `cancel_after_failure` ends a run a failed test leaves active, as one bounded step (its status
read included), and never raises: the test then re-raises its own failure or cancellation.
"""

import asyncio
import time
from datetime import datetime

PAUSABLE = ("running", "waiting", "scheduled")           # core/pause.py
EVIDENCE = {"executed": "completed_at", "signal": "signal_received_at"}
LAST = {}                                                # run id -> its last observation


def _fields(task):
    return {k: (task or {}).get(k) for k in ("status", "started_at", "executed_at", "completed_at",
                                             "signal_received_at", "attempts")}


async def _bounded(awaitable, seconds, what):
    try:
        return await asyncio.wait_for(awaitable, seconds)
    except asyncio.TimeoutError:
        raise AssertionError(f"{what}: no answer within {seconds:.1f} s") from None


async def task_named(c, wf, name, seconds=10.0):
    for t in await _bounded(c.get_workflow_tasks(wf), seconds, f"listing the tasks of {wf}"):
        t = t if isinstance(t, dict) else t.__dict__
        if t.get("name") == name:
            return t
    return None


async def run_state(c, wf, seconds=10.0):
    return (await _bounded(c.get_workflow(wf), seconds, f"reading run {wf}")).get("state", {}) or {}


async def _observe(c, wf, name, deadline):
    left = max(0.5, deadline - time.monotonic())
    task = await task_named(c, wf, name, left)
    state = await run_state(c, wf, max(0.5, deadline - time.monotonic()))
    LAST[wf] = {"task": name, "seen": _fields(task), "run": {k: state.get(k) for k in ("status", "paused_at")},
                "at": time.monotonic()}
    return task, state


async def until_pausable_with(c, wf, name, task_status, timeout=30.0, every=0.05):
    """Until task `name` has `task_status` and the run is pausable, seen in one round. Fails on expiry with the
    last observation, and at once if a task that must be running has already completed."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            task, state = await _observe(c, wf, name, deadline)
        except AssertionError as e:
            raise AssertionError(f"{e}; last: {LAST.get(wf)}") from None
        if task and task.get("status") == task_status and state.get("status") in PAUSABLE:
            return task, state
        if task_status == "running" and task and task.get("status") == "completed":
            raise AssertionError(f"{name} completed before the run could be paused: {LAST[wf]}")
        if time.monotonic() > deadline:
            raise AssertionError(f"{name} {task_status} in a pausable run not seen within {timeout} s; "
                                 f"last: {LAST[wf]}")
        await asyncio.sleep(every)


def _time(value, what):
    if not value:
        raise AssertionError(f"{what} is missing")
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise AssertionError(f"{what} is not an ISO time: {value!r}") from None


def finished_after_pause(task, state, kind):
    """The pause evidence of one observation (pure): the task is completed, the run still paused, and the
    task's own completion field (by kind) strictly later than paused_at."""
    field = EVIDENCE[kind]
    seen = {"task": _fields(task), "run": {k: state.get(k) for k in ("status", "paused_at")}}
    assert task and task.get("status") == "completed", f"not completed: {seen}"
    assert state.get("status") == "paused", f"the run is no longer paused at the completion: {seen}"
    paused_at = _time(state.get("paused_at"), "the run's paused_at")
    done_at = _time(task.get(field), f"the task's {field} ({kind} task)")
    assert done_at > paused_at, f"{field} {done_at.isoformat()} is not after paused_at {paused_at.isoformat()}: {seen}"
    return done_at


async def completed_while_paused(c, wf, name, kind="executed", timeout=30.0, every=0.1):
    """Until task `name` is completed; then its completion evidence (by kind) must follow the pause, the run
    still paused. Returns the task."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            task, state = await _observe(c, wf, name, deadline)
        except AssertionError as e:
            raise AssertionError(f"{e}; last: {LAST.get(wf)}") from None
        if task and task.get("status") == "completed":
            finished_after_pause(task, state, kind)
            return task
        if time.monotonic() > deadline:
            raise AssertionError(f"{name} not completed while paused within {timeout} s; last: {LAST[wf]}")
        await asyncio.sleep(every)


async def cancel_after_failure(c, wf, seconds=10.0):
    """After a failed or cancelled test: one bounded step - read the run, cancel it if still active. Never raises
    (its own failure, timeout or cancellation is printed); the caller re-raises its original exception."""
    async def step():
        status = (await c.get_workflow(wf)).get("state", {}).get("status")
        if status not in ("completed", "failed", "cancelled"):
            await c.cancel_workflow(wf)
        return status
    try:
        status = await asyncio.wait_for(step(), seconds)
        print(f"cleanup after a failed test: {wf} was {status}; last observation: {LAST.get(wf)}")
    except BaseException as e:                               # reported, never raised over the original
        print(f"cleanup after a failed test: {wf} not cancelled ({e!r}); last observation: {LAST.get(wf)}")
