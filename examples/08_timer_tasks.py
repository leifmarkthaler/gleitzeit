#!/usr/bin/env python3
"""
A pause between two steps: a timer task (timer/sleep) - it waits on the
server, no worker is held while it waits. timer/wait_until waits for a point
in time instead (docs/features/timers.md).

    python examples/08_timer_tasks.py

Needs: Gleitzeit running (`gleitzeit serve`).
"""

import asyncio

from gleitzeit.client import GleitzeitClient

WORKFLOW = {"name": "timer-pause", "tasks": [
    {"name": "before", "type": "python", "params": {"code": "import time\nresult = time.time()"}},
    {"name": "pause", "type": "timer", "method": "timer/sleep", "depends_on": ["before"], "params": {"duration": 3}},
    {"name": "after", "type": "python", "depends_on": ["before", "pause"],
     "params": {"code": "import time\nresult = round(time.time() - inputs['before'], 1)"}},
]}


async def main():
    async with GleitzeitClient("http://localhost:8000") as client:
        run = await client.submit_workflow(WORKFLOW)
        status = await client.wait_for_workflow(run.workflow_id, timeout=60)
        after = next(t for t in await client.get_workflow_tasks(run.workflow_id) if t["name"] == "after")
        seconds = await client.get_task_result(after["task_id"], run.workflow_id)
        print(f"{run.workflow_id}: {status.status} - {seconds} s from before to after (the timer: 3 s)")


if __name__ == "__main__":
    asyncio.run(main())
