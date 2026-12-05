# Gleitzeit Examples

Start Gleitzeit first (`gleitzeit serve`, or `make up` for Docker), then run the
examples from the repository root.

## Python client examples

```bash
python examples/01_quick_start.py
```

| Example | Shows | Needs |
|---|---|---|
| [01_quick_start.py](01_quick_start.py) | Submit a workflow, wait, read the result | - |
| [02_sequential_tasks.py](02_sequential_tasks.py) | `depends_on`, passing results via `inputs` | - |
| [03_parallel_tasks.py](03_parallel_tasks.py) | Parallel tasks and a fan-in task | - |
| [04_websocket_monitoring.py](04_websocket_monitoring.py) | Live progress over WebSocket | - |
| [05_batch_submission.py](05_batch_submission.py) | Submitting many workflows | - |
| [06_etl_pipeline.py](06_etl_pipeline.py) | Extract / transform / load with validation | - |
| [07_ollama_llm.py](07_ollama_llm.py) | LLM task with Ollama | Ollama + `ollama pull llama3.2` |
| [08_timer_tasks.py](08_timer_tasks.py) | Delays with timer tasks | - |
| [09_signal_communication.py](09_signal_communication.py) | Signals inside a workflow | - |
| [10_vllm_llm.py](10_vllm_llm.py) | LLM tasks with vLLM | vLLM server on port 8001 |
| [11_python_workflows.py](11_python_workflows.py) | Workflows as Python functions (`@gleitzeit.task`, `@gleitzeit.workflow`) | - |
| [ollama_example.py](ollama_example.py) | Calling the Ollama handler directly | Ollama + `ollama pull llama3.2` |

## YAML workflows

```bash
gleitzeit submit --wait examples/http_workflow.yaml
gleitzeit submit --show-result examples/claude_text_workflow.yaml   # also prints the final result
```

| Workflow | Shows | Needs |
|---|---|---|
| [http_workflow.yaml](http_workflow.yaml) | GET/POST/PUT/PATCH/DELETE, auth, `expected_status`, rate limits | Internet (public test APIs) |
| [validation_workflow.yaml](validation_workflow.yaml) | Validation tasks: skip / assert / gate, `${task.field}` references | - |
| [simple_validation_test.yaml](simple_validation_test.yaml) | One validation that skips a task | - |
| [signal_workflow.yaml](signal_workflow.yaml) + [signal_consumer_workflow.yaml](signal_consumer_workflow.yaml) | Signals between workflows (broadcast + reply) | Submit the consumer first, see the file header |
| [circuit_breaker_workflow.yaml](circuit_breaker_workflow.yaml) | Circuit breaker around Ollama | Ollama + `ollama pull llama3.2` |
| [claude_text_workflow.yaml](claude_text_workflow.yaml) | `shell` tasks: write and edit a text with the Claude Code CLI | Claude Code installed and logged in |

## Writing tasks

```yaml
tasks:
  - name: fetch               # your name for the task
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

- Results of dependencies arrive in `inputs`, keyed by task name.
- Anywhere in `params` (also inside code and arguments), `${fetch.field}`
  inserts a value from another task's result: `${fetch}` is the whole result,
  `${fetch.rows.0}` an element of a list. The task must depend on `fetch`
  (directly or through others) - validation rejects it otherwise. If the field
  does not exist, the task fails with `[TASK_PARAMETER_ERROR]`.
- `${name}` where `name` is no task of the workflow is plain text (a Python
  f-string, a shell variable); validation warns, in case it is a typo.
  `$${...}` is always the literal text `${...}`.
- Unknown parameters are rejected (with a "did you mean"), e.g. `method` in the
  `params` of an http task: the HTTP method is the task's `method: http/post`.
- Python tasks: see [docs/handlers/PYTHON_HANDLER.md](../docs/handlers/PYTHON_HANDLER.md);
  command-line programs: [docs/handlers/SHELL_HANDLER.md](../docs/handlers/SHELL_HANDLER.md).
- Nested workflows (`type: workflow`) are not supported (removed in 0.0.8).
