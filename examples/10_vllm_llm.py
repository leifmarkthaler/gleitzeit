#!/usr/bin/env python3
"""
A vLLM server as a task: the models it serves, a question, and a follow-up
that builds on the answer.

    VLLM_MODEL=Qwen/Qwen2.5-1.5B-Instruct python examples/10_vllm_llm.py

Needs: Gleitzeit running (`gleitzeit serve`) and vLLM on port 8001 (8000 is
Gleitzeit's API), serving a chat model - e.g.
`vllm serve Qwen/Qwen2.5-1.5B-Instruct --port 8001`. vLLM speaks the OpenAI
API, so `type: openai` with an endpoint works as well (docs/handlers/openai.md).
"""

import asyncio
import os
import sys

from gleitzeit.client import GleitzeitClient

MODEL = os.environ.get("VLLM_MODEL") or sys.exit("set VLLM_MODEL to the model vLLM serves")


def chat(name, messages, **extra):
    return {"name": name, "type": "vllm", "method": "vllm/chat", "timeout": 120, **extra,
            "params": {"model": MODEL, "messages": messages, "max_tokens": 200}}


QUESTION = "What is a message queue? Two sentences."
WORKFLOW = {"name": "vllm-chat", "tasks": [
    {"name": "models", "type": "vllm", "method": "vllm/models", "params": {}},
    chat("ask", [{"role": "user", "content": QUESTION}]),
    chat("follow_up", [{"role": "user", "content": QUESTION},
                       {"role": "assistant", "content": "${ask.response}"},          # the first answer
                       {"role": "user", "content": "Give one example of where it is used."}],
         depends_on=["ask"]),
]}


async def main():
    async with GleitzeitClient("http://localhost:8000") as client:
        run = await client.submit_workflow(WORKFLOW)
        status = await client.wait_for_workflow(run.workflow_id, timeout=300)
        print(f"{run.workflow_id}: {status.status}")
        for task in await client.get_workflow_tasks(run.workflow_id):
            if task["status"] != "completed":
                print(f"{task['name']}: {task['status']} {task.get('error') or ''}")
                continue
            result = await client.get_task_result(task["task_id"], run.workflow_id)
            print(f"{task['name']}: {result if task['name'] == 'models' else result['response'].strip()}")


if __name__ == "__main__":
    asyncio.run(main())
