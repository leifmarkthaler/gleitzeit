#!/usr/bin/env python3
"""
The client: a workflow as data, submitted to Gleitzeit - for programs that
build workflows themselves (as a dict, or YAML) rather than with
@gz.workflow (python_workflows.py).

    python examples/01_quick_start.py

1. submit  - numbers, then square and cube in parallel, then a combine step
             that gets both results through `inputs` (by task name)
2. results - each task's result, by its name
3. audit   - the run's report and its history, verified (each version of the
             graph is a content-addressed commit)
4. replay  - the run again from `combine` with a changed definition: what did
             not change is reused, the replay is linked to the original

Needs: Gleitzeit running (`gleitzeit serve`).
"""

import asyncio
import copy

from gleitzeit.client import GleitzeitClient

WORKFLOW = {
    "name": "squares-and-cubes",
    "tasks": [
        {"name": "numbers", "type": "python", "params": {"code": "result = list(range(1, 6))"}},
        {"name": "square", "type": "python", "depends_on": ["numbers"],          # these two run in parallel
         "params": {"code": "result = [n * n for n in inputs['numbers']]"}},
        {"name": "cube", "type": "python", "depends_on": ["numbers"],
         "params": {"code": "result = [n ** 3 for n in inputs['numbers']]"}},
        {"name": "combine", "type": "python", "depends_on": ["square", "cube"],
         "params": {"code": "result = {'squares': sum(inputs['square']), 'cubes': sum(inputs['cube'])}"}},
    ],
}


async def results_of(client, workflow_id):
    """Each task's result, by its name."""
    return {t["name"]: await client.get_task_result(t["task_id"], workflow_id)
            for t in await client.get_workflow_tasks(workflow_id)}


async def main():
    # The client finds the API token on this machine (elsewhere: api_key=...)
    async with GleitzeitClient("http://localhost:8000") as client:
        run = await client.submit_workflow(WORKFLOW)
        status = await client.wait_for_workflow(run.workflow_id, timeout=60)
        print(f"1. {run.workflow_id}: {status.status}")

        results = await results_of(client, run.workflow_id)
        print(f"2. combine: {results['combine']}  (square: {results['square']})")

        report = await client.get_workflow_report(run.workflow_id)
        history = await client.get_workflow_history(run.workflow_id, verify=True)
        print(f"3. report: {report['run']['status']}, {len(report['tasks'])} tasks, "
              f"{len(report['checks'])} things that stand out (failures, retries, ...); "
              f"history: {len(history['versions'])} versions, verified: {history['verified']}")

        changed = copy.deepcopy(WORKFLOW)
        changed["tasks"][3]["params"]["code"] = ("result = {'squares': sum(inputs['square']), "
                                                 "'cubes': sum(inputs['cube']), 'ratio': sum(inputs['cube']) / sum(inputs['square'])}")
        replay = await client.replay_workflow(run.workflow_id, workflow=changed)
        await client.wait_for_workflow(replay["workflow_id"], timeout=60)
        again = await results_of(client, replay["workflow_id"])
        print(f"4. replay {replay['workflow_id']}: reused {replay['reused']}, ran again {replay['rerun']}")
        print(f"   combine: {again['combine']}")


if __name__ == "__main__":
    asyncio.run(main())
