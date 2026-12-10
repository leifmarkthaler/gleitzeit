"""A running task is watched for a cancel (task_execution_worker._execute_cancellable).
Audit 0.5.6, E6: a Redis error in that poll ended the wait and left the
handler running unwatched - reported failed, retried, and still going."""

import asyncio
import logging
from types import SimpleNamespace

from gleitzeit.workers.task_execution_worker import TaskExecutionWorker


def watcher(answers):
    """A stand-in worker whose cancel checks give `answers` in turn (an
    exception is raised)."""
    answers = list(answers)

    async def was_cancelled(task_id, workflow_id):
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer
    return SimpleNamespace(CANCEL_POLL_SECONDS=0.05, _was_cancelled=was_cancelled,
                           logger=logging.getLogger("test"))


class Handler:
    def __init__(self, seconds):
        self.seconds, self.finished, self.stopped = seconds, False, False

    async def execute(self, task):
        try:
            await asyncio.sleep(self.seconds)
        except asyncio.CancelledError:
            self.stopped = True
            raise
        self.finished = True
        return "done"


async def run(worker, handler):
    return await TaskExecutionWorker._execute_cancellable(worker, handler, None, "t", "w")


async def test_a_failing_cancel_check_does_not_end_the_watch():
    handler = Handler(0.3)
    result = await run(watcher([ConnectionError("redis gone"), False]), handler)
    assert result == "done" and handler.finished


async def test_redis_down_for_the_whole_task_the_task_still_finishes():
    handler = Handler(0.3)
    assert await run(watcher([ConnectionError("redis gone")]), handler) == "done"


async def test_a_cancel_after_a_failed_check_still_stops_it():
    handler = Handler(5)
    assert await run(watcher([ConnectionError("redis gone"), True]), handler) is None
    assert handler.stopped and not handler.finished


async def test_whatever_ends_the_watch_stops_the_handler():
    handler = Handler(5)

    async def broken(task_id, workflow_id):
        raise RuntimeError("not a Redis error")
    worker = SimpleNamespace(CANCEL_POLL_SECONDS=0.05, _was_cancelled=broken, logger=logging.getLogger("test"))
    worker._was_cancelled = broken
    task = asyncio.ensure_future(run(worker, handler))
    await asyncio.sleep(0.2)
    task.cancel()                                   # the worker stopping
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    assert handler.stopped and not handler.finished
