"""Long work on a worker's event loop, done in parts.

A worker's event loop also dispatches every other run's tasks, one Redis round trip per turn of the
loop. Work that runs for long without awaiting - a large run's evidence records, its report - is
done in parts: after `every` items or SLICE_S seconds, whichever comes first, the loop's other work
runs before the next part. Yielding only by count left each part long enough to hold up work that
needs many short turns.
"""

import asyncio
import time

SLICE_S = 0.005            # seconds of work between yields to the loop


class Pace:
    """Call `await pace()` once per item."""

    def __init__(self, every: int):
        self.every = every
        self.count = 0
        self.since = time.perf_counter()

    async def __call__(self) -> None:
        self.count += 1
        if self.count >= self.every or time.perf_counter() - self.since >= SLICE_S:
            await asyncio.sleep(0)
            self.count = 0
            self.since = time.perf_counter()
