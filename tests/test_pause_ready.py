"""The pause-test helper tests/pause_ready.py, on a scripted stand-in client (no stack, no Redis).

Controls of the helper's branches: readiness needs the task state and a pausable run in one round; a task that
must be running and has completed fails at once; expiry and a slow request fail with the last observation; the
pause evidence is the writer's field by kind - `completed_at` for an executed task, `signal_received_at` for a
signal wait - strictly after `paused_at`, the run still paused; a missing, unparseable, earlier, equal or
wrong-kind time fails; a task that finishes between two observations is judged on the round that saw it
finished; the cleanup is one bounded step that never raises, also when cancelled."""

import asyncio

import pytest

import pause_ready

P = "2026-12-22T10:00:01"


class Client:
    """Scripted rounds: each round returns the next (task, run state); the last one repeats."""

    def __init__(self, rounds, slow=0.0, cancel_error=None):
        self.rounds, self.i, self.slow, self.cancel_error, self.cancelled = rounds, 0, slow, cancel_error, []

    def _now(self):
        return self.rounds[min(self.i, len(self.rounds) - 1)]

    async def get_workflow_tasks(self, wf):
        if self.slow:
            await asyncio.sleep(self.slow)
        task = self._now()[0]
        return [dict(task, name="t")] if task else []

    async def get_workflow(self, wf):
        state = self._now()[1]
        self.i += 1
        return {"state": state}

    async def cancel_workflow(self, wf):
        self.cancelled.append(wf)
        if self.cancel_error:
            raise self.cancel_error


# ------------------------------------------------------------------ readiness

@pytest.mark.asyncio
async def test_ready_only_with_the_task_state_and_a_pausable_run_in_one_round():
    c = Client([({"status": "running"}, {"status": "loaded"}), ({"status": "running"}, {"status": "running"})])
    _, state = await pause_ready.until_pausable_with(c, "w1", "t", "running", timeout=2, every=0)
    assert state["status"] == "running" and c.i == 2


@pytest.mark.asyncio
async def test_a_running_run_without_the_task_started_expires_with_the_last_observation():
    c = Client([({"status": "pending"}, {"status": "running"})])
    with pytest.raises(AssertionError, match=r"not seen within .*last:.*'pending'"):
        await pause_ready.until_pausable_with(c, "w2", "t", "running", timeout=0.2, every=0.01)


@pytest.mark.asyncio
async def test_a_task_completed_before_the_pause_fails_at_once():
    c = Client([({"status": "completed"}, {"status": "running"})])
    with pytest.raises(AssertionError, match="completed before the run could be paused"):
        await pause_ready.until_pausable_with(c, "w3", "t", "running", timeout=5, every=0)
    assert c.i == 1


@pytest.mark.asyncio
async def test_a_slow_request_is_reported_with_the_last_observation():
    c = Client([({"status": "pending"}, {"status": "running"})], slow=5.0)
    pause_ready.LAST["w4"] = {"seen": "before"}
    with pytest.raises(AssertionError, match=r"no answer within .*last: \{'seen': 'before'\}"):
        await pause_ready.until_pausable_with(c, "w4", "t", "running", timeout=0.3, every=0)


# ------------------------------------------------------------------ pause evidence by kind (pure)

@pytest.mark.parametrize("kind, task, ok", [
    ("executed", {"status": "completed", "completed_at": "2026-12-22T10:00:02"}, True),
    ("executed", {"status": "completed", "completed_at": "2026-12-22T10:00:01"}, False),        # equal
    ("executed", {"status": "completed", "completed_at": "2026-12-22T10:00:00"}, False),        # earlier
    ("executed", {"status": "completed"}, False),                                               # missing
    ("executed", {"status": "completed", "completed_at": "soon"}, False),                       # not a time
    ("executed", {"status": "completed", "signal_received_at": "2026-12-22T10:00:02"}, False),  # wrong kind
    ("signal", {"status": "completed", "signal_received_at": "2026-12-22T10:00:02"}, True),
    ("signal", {"status": "completed", "signal_received_at": "2026-12-22T10:00:01"}, False),    # equal
    ("signal", {"status": "completed", "signal_received_at": "2026-12-22T10:00:00"}, False),    # earlier
    ("signal", {"status": "completed"}, False),                                                 # missing
    ("signal", {"status": "completed", "completed_at": "2026-12-22T10:00:02"}, False),          # wrong kind
    ("signal", {"status": "waiting", "signal_received_at": "2026-12-22T10:00:02"}, False),      # not completed
])
def test_pause_evidence_by_kind(kind, task, ok):
    state = {"status": "paused", "paused_at": P}
    if ok:
        pause_ready.finished_after_pause(task, state, kind)
    else:
        with pytest.raises(AssertionError):
            pause_ready.finished_after_pause(task, state, kind)


def test_a_completion_seen_after_the_resume_is_not_pause_evidence():
    with pytest.raises(AssertionError, match="no longer paused"):
        pause_ready.finished_after_pause({"status": "completed", "completed_at": "2026-12-22T10:00:02"},
                                         {"status": "running", "paused_at": P}, "executed")


@pytest.mark.asyncio
async def test_a_task_finishing_between_observations_is_judged_on_the_round_that_saw_it():
    c = Client([({"status": "running"}, {"status": "paused", "paused_at": P}),
                ({"status": "completed", "completed_at": "2026-12-22T10:00:03"}, {"status": "paused", "paused_at": P})])
    task = await pause_ready.completed_while_paused(c, "w5", "t", timeout=2, every=0)
    assert task["status"] == "completed" and c.i == 2


# ------------------------------------------------------------------ cleanup

@pytest.mark.asyncio
async def test_the_cleanup_never_raises_its_own_failure():
    c = Client([(None, {"status": "paused"})], cancel_error=RuntimeError("cancel refused"))
    await pause_ready.cancel_after_failure(c, "w6", seconds=1)
    assert c.cancelled == ["w6"]


@pytest.mark.asyncio
async def test_the_cleanup_is_one_bounded_step_including_its_status_read():
    c = Client([(None, {"status": "paused"})])

    async def stuck(wf):
        await asyncio.sleep(30)
    c.get_workflow = stuck
    started = asyncio.get_running_loop().time()
    await pause_ready.cancel_after_failure(c, "w7", seconds=0.2)
    assert asyncio.get_running_loop().time() - started < 2 and c.cancelled == []


@pytest.mark.asyncio
async def test_a_cancelled_test_keeps_its_cancellation_after_the_cleanup():
    c = Client([(None, {"status": "running"})])

    async def body():
        try:
            await asyncio.sleep(30)
        except BaseException:
            await pause_ready.cancel_after_failure(c, "w8", seconds=1)
            raise
    task = asyncio.ensure_future(body())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.cancelled == ["w8"]
