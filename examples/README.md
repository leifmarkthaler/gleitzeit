# Examples

Runnable examples: workflow files for `gleitzeit submit`, and Python scripts
using workflows as functions or the client. Start Gleitzeit first
(`gleitzeit serve`, or `make up` for Docker), then run them from the
repository root.

Multi-agent patterns - fan-out, race, vote, reflection loop, router, human
approval, planner, several steps and a loop per item, an agent loop with tools; all of them with a local model too - are in [agentic/](agentic/README.md).

## YAML workflows

```bash
gleitzeit submit --wait examples/http_workflow.yaml
gleitzeit submit --show-result examples/claude_text_workflow.yaml   # also prints the final result
```

| Workflow | Shows | Needs |
|---|---|---|
| [http_workflow.yaml](http_workflow.yaml) | GET/POST/PUT/PATCH/DELETE, auth, `expected_status`, rate limits | Internet (public test APIs) |
| [validation_workflow.yaml](validation_workflow.yaml) | Validation tasks: `evaluate` with `on_failure: skip`, `assert`, and a `gate` that picks which of the tasks after it run (ends `completed_with_skips`) | - |
| [simple_validation_test.yaml](simple_validation_test.yaml) | One check that skips a task when a value is too small | - |
| [signal_workflow.yaml](signal_workflow.yaml) + [signal_consumer_workflow.yaml](signal_consumer_workflow.yaml) | Signals within a workflow and between workflows (broadcast and reply) | Submit the consumer first, see the file header |
| [circuit_breaker_workflow.yaml](circuit_breaker_workflow.yaml) | The circuit breaker around Ollama calls | Ollama + `ollama pull qwen3.5:4b` |
| [claude_text_workflow.yaml](claude_text_workflow.yaml) | `shell` tasks: write and edit a text with the Claude Code CLI | Claude Code installed and logged in |

## Python

```bash
python examples/11_python_workflows.py
```

| Example | Shows | Needs |
|---|---|---|
| [11_python_workflows.py](11_python_workflows.py) | Workflows as Python functions (`@gleitzeit.task`, `@gleitzeit.workflow`): sequential, parallel, dynamic, shell tasks, failures, YAML | - |
| [01_quick_start.py](01_quick_start.py) | The client: submit a workflow, wait, read the result | - |
| [02_sequential_tasks.py](02_sequential_tasks.py) | `depends_on`, results passed through `inputs` | - |
| [03_parallel_tasks.py](03_parallel_tasks.py) | Parallel tasks and a task that combines them | - |
| [04_websocket_monitoring.py](04_websocket_monitoring.py) | Live progress over the WebSocket, with callbacks | - |
| [05_batch_submission.py](05_batch_submission.py) | Submitting many workflows at once | - |
| [06_etl_pipeline.py](06_etl_pipeline.py) | Extract, transform (with a checking step in Python), load | - |
| [07_ollama_llm.py](07_ollama_llm.py) | An LLM task with Ollama (uses `$OLLAMA_MODEL`, else qwen3.5:4b, else the first installed model) | Ollama with a model |
| [08_timer_tasks.py](08_timer_tasks.py) | Delays with timer tasks | - |
| [09_signal_communication.py](09_signal_communication.py) | `signal/send` and `signal/broadcast` tasks (nothing in this run waits for them - see the signal YAML files for that) | - |
| [10_vllm_llm.py](10_vllm_llm.py) | LLM tasks with vLLM | vLLM server on port 8001 |
| [ollama_example.py](ollama_example.py) | Calls the Ollama handler class directly, without a workflow - uses internals (`OllamaHandler`, `core.models.Task`), not a user API; workflows use `type: ollama` as in 07 | Ollama + `ollama pull qwen3.5:4b` |

Maps, loops and the combinators (`gz.map`, `gz.loop`, `gz.first`, ...) in
Python: [docs/PYTHON_API.md](../docs/PYTHON_API.md).

## Writing tasks

```yaml
name: fetch-and-count
tasks:
  - name: fetch               # every task has a name
    type: http
    retry: {max_attempts: 3}  # transient errors (network, 5xx) are retried
    params:
      url: https://api.example.com/data

  - name: process
    type: python
    depends_on: [fetch]
    params:
      code: |
        data = inputs["fetch"]          # results of dependencies, by task name
        result = {"count": len(data)}   # the task's result
```

- Results of dependencies arrive in `inputs`, by task name; `${fetch.field}`
  in params inserts a value from another task's result.
- One task per item of a list (`map:`), repeated steps (`loop:`) and join
  rules: [docs/patterns/](../docs/README.md#patterns). There is no
  `type: workflow` (nested workflows) - use a map body or a loop.
- Every field: [docs/workflows.md](../docs/workflows.md). Task types:
  [python](../docs/handlers/python.md), [shell](../docs/handlers/shell.md),
  [http](../docs/handlers/http.md), [more](../docs/README.md#handlers).
