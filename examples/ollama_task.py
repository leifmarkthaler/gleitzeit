#!/usr/bin/env python3
"""
A local language model as a task: Ollama writes a haiku.

    python examples/ollama_task.py

Prerequisites:
- Ollama running (https://ollama.com), with at least one model pulled,
  e.g. `ollama pull qwen3.5:4b`
- Gleitzeit running: `gleitzeit serve`

The model: $OLLAMA_MODEL, else qwen3.5:4b if it is installed, else the first
installed model. Reasoning models (qwen3, deepseek-r1, ...) answer much faster
with `think: false`, which this example sets.
"""

import asyncio
import json
import os
import sys
import urllib.request

from gleitzeit.client import GleitzeitClient

# Only to pick a model: the task runs on a worker, with the Ollama of its configuration
# (gleitzeit.yaml) - the same one as here on one machine, maybe not with remote workers.
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")


def pick_model() -> str:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=5) as resp:
            installed = [m["name"] for m in json.load(resp).get("models", [])]
    except Exception as e:
        sys.exit(f"Ollama is not reachable at {OLLAMA_URL} ({e}) - start it, or set OLLAMA_URL")
    if not installed:
        sys.exit("No Ollama model installed - e.g. `ollama pull qwen3.5:4b`")
    wanted = os.environ.get("OLLAMA_MODEL")
    if wanted:
        if wanted not in installed and f"{wanted}:latest" not in installed:
            sys.exit(f"OLLAMA_MODEL={wanted} is not installed. Installed: {', '.join(installed)}")
        return wanted
    return next((m for m in installed if m.startswith("qwen3.5")), installed[0])


async def main():
    model = pick_model()
    print(f"model: {model}")

    async with GleitzeitClient('http://localhost:8000') as client:
        workflow = {
            'name': 'ollama-haiku',
            'tasks': [{
                'name': 'haiku',
                'type': 'ollama',
                'timeout': 120,
                'params': {
                    'model': model,
                    'prompt': 'Write a haiku about distributed systems. Answer with the haiku only.',
                    'think': False,
                    'options': {'temperature': 0.7},
                },
            }],
        }

        response = await client.submit_workflow(workflow)
        status = await client.wait_for_workflow(response.workflow_id, timeout=150)
        print(f"{response.workflow_id}: {status.status}")

        task = (await client.get_workflow_tasks(response.workflow_id))[0]
        if status.status != "completed":
            print(task.get("error"))
            return
        result = await client.get_task_result(task["task_id"], response.workflow_id)
        print(f"\n{result.get('response', '').strip()}\n")


if __name__ == "__main__":
    asyncio.run(main())
