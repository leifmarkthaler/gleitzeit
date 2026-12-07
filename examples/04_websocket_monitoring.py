#!/usr/bin/env python3
"""
Live progress over the WebSocket: callbacks as each task finishes and when
the run ends - instead of asking again and again.

    python examples/04_websocket_monitoring.py

Needs: Gleitzeit running (`gleitzeit serve`).
"""

import asyncio

from gleitzeit.client import GleitzeitClient

WORKFLOW = {"name": "websocket-progress", "tasks": [
    {"name": f"step_{i}", "type": "python", **({"depends_on": [f"step_{i - 1}"]} if i > 1 else {}),
     "params": {"code": f"import time\ntime.sleep(1)\nresult = {i}"}}
    for i in range(1, 4)]}


async def main():
    async with GleitzeitClient("http://localhost:8000") as client:
        run = await client.submit_workflow(WORKFLOW)
        print(f"submitted {run.workflow_id}")

        def task_done(event):
            print(f"  task done: {event.get('task_id')}")

        def finished(event):
            print(f"run finished: {event.get('event_type')}")

        # returns at once - the callbacks fire in the background while this program goes on
        listening = await client.wait_for_workflow_async(run.workflow_id, on_task_complete=task_done,
                                                         on_complete=finished, on_failure=finished, timeout=60)
        print("doing other work meanwhile ...")
        await listening                            # until the run has finished


if __name__ == "__main__":
    asyncio.run(main())
