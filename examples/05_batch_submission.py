#!/usr/bin/env python3
"""
Many runs at once: submit_workflows_batch sends them with a limit on how many
requests are in flight; then each run's result.

    python examples/05_batch_submission.py

Needs: Gleitzeit running (`gleitzeit serve`).
"""

import asyncio

from gleitzeit.client import GleitzeitClient


def workflow(i):
    return {"name": f"batch-{i}", "tasks": [
        {"name": "calculate", "type": "python", "params": {"inputs": {"n": i}, "code":
            "import math\nn = inputs['n']\nresult = {'n': n, 'square': n * n, 'sqrt': round(math.sqrt(n), 3)}"}}]}


async def main():
    async with GleitzeitClient("http://localhost:8000") as client:
        runs = await client.submit_workflows_batch([workflow(i) for i in range(1, 11)], max_concurrent=5)
        print(f"submitted {len(runs)} runs")
        for run in runs:
            status = await client.wait_for_workflow(run.workflow_id, timeout=60)
            task = (await client.get_workflow_tasks(run.workflow_id))[0]
            result = await client.get_task_result(task["task_id"], run.workflow_id) if status.status == "completed" else None
            print(f"  {run.workflow_id}: {status.status} {result}")


if __name__ == "__main__":
    asyncio.run(main())
