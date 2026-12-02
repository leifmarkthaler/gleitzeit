"""Workers with long sleep intervals must honour SIGTERM immediately."""

import asyncio
import time

import pytest

from gleitzeit.workers.base import BaseWorker, WorkerConfig


class IntervalWorker(BaseWorker):
    """Timer-style loop like the reconciliation worker (long interval between scans)."""

    async def on_initialize(self):
        pass

    def get_base_streams(self):
        return []

    async def process_message(self, stream, message_id, data):
        return True

    async def run(self):
        self._running = True
        self.cycles = 0
        while self._running:
            self.cycles += 1
            await self.sleep_unless_stopped(60)


def _worker():
    return IntervalWorker(WorkerConfig(worker_type="t", worker_id="t-0", consumer_group="g"))


@pytest.mark.asyncio
async def test_shutdown_interrupts_long_sleep():
    w = _worker()
    task = asyncio.create_task(w.run())
    await asyncio.sleep(0.2)

    start = time.monotonic()
    w._handle_shutdown()             # what the SIGTERM handler calls
    await asyncio.wait_for(task, timeout=2)

    assert time.monotonic() - start < 0.5
    assert w.cycles == 1


@pytest.mark.asyncio
async def test_sleep_runs_full_interval_when_not_stopped():
    w = _worker()
    w._running = True
    start = time.monotonic()
    stopped = await w.sleep_unless_stopped(0.2)
    assert stopped is False
    assert time.monotonic() - start >= 0.19
