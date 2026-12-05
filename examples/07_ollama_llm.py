#!/usr/bin/env python3
"""
Ollama LLM Example
==================
Generates a haiku with a local Ollama model.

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

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")


def pick_model() -> str:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=5) as resp:
            installed = [m["name"] for m in json.load(resp).get("models", [])]
    except Exception as e:
        sys.exit(f"✗ Ollama is not reachable at {OLLAMA_URL} ({e}) - start it, or set OLLAMA_URL")
    if not installed:
        sys.exit("✗ No Ollama model installed - e.g. `ollama pull qwen3.5:4b`")
    wanted = os.environ.get("OLLAMA_MODEL")
    if wanted:
        if wanted not in installed and f"{wanted}:latest" not in installed:
            sys.exit(f"✗ OLLAMA_MODEL={wanted} is not installed. Installed: {', '.join(installed)}")
        return wanted
    return next((m for m in installed if m.startswith("qwen3.5")), installed[0])


async def main():
    model = pick_model()
    print(f"✓ Using model {model}")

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
        print(f"✓ Submitted: {response.workflow_id}")
        print("⏳ Generating...")
        status = await client.wait_for_workflow(response.workflow_id, timeout=150)
        print(f"✓ Ollama workflow completed: {status.status}")

        task = (await client.get_workflow_tasks(response.workflow_id))[0]
        if status.status != "completed":
            print(f"✗ {task.get('error')}")
            return
        result = await client.get_task_result(task["task_id"], response.workflow_id)
        print(f"\n📝 Haiku:\n\n{result.get('response', '').strip()}\n")


if __name__ == "__main__":
    print("=" * 60)
    print("Ollama LLM Example")
    print("=" * 60)
    asyncio.run(main())
