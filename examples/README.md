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
| [files_workflow.yaml](files_workflow.yaml) | Files of a run: a task writes files (`output_dir`), Python and shell tasks read them (`files:`), a download kept as a file (`save_as`) - shown in the UI with who wrote and read each one | Internet (the download) |
| [json_answers.yaml](json_answers.yaml) | A model's answer as data: the JSON found on the server (`extract: json`, asked again if missing), checked against a schema (`json/validate`), almost-JSON repaired (`json/repair`) | Ollama + `ollama pull qwen3.5:4b` |
| [research_workflow.yaml](research_workflow.yaml) | Research sources: a PubMed search, open-access full texts as files and a step reading them; one search across OpenAlex, arXiv and Crossref, a publication looked up and checked | Internet |
| [http_workflow.yaml](http_workflow.yaml) | GET/POST/PUT/PATCH/DELETE, auth, `expected_status`, rate limits | Internet (public test APIs) |
| [validation_workflow.yaml](validation_workflow.yaml) | Validation tasks: `evaluate` with `on_failure: skip`, `assert`, and a `gate` that picks which of the tasks after it run (ends `completed_with_skips`) | - |
| [signal_workflow.yaml](signal_workflow.yaml) + [signal_consumer_workflow.yaml](signal_consumer_workflow.yaml) | Signals within a workflow and between workflows (broadcast and reply) | Submit the consumer first, see the file header |
| [claude_text_workflow.yaml](claude_text_workflow.yaml) | `shell` tasks: write and edit a text with the Claude Code CLI | Claude Code installed and logged in |

## Python

```bash
python examples/11_python_workflows.py
```

| Example | Shows | Needs |
|---|---|---|
| [11_python_workflows.py](11_python_workflows.py) | Workflows as Python functions (`@gleitzeit.task`, `@gleitzeit.workflow`): sequential, parallel, dynamic, shell tasks, failures, YAML | - |
| [01_quick_start.py](01_quick_start.py) | The client: submit a workflow, wait, read the result | - |
| [04_websocket_monitoring.py](04_websocket_monitoring.py) | Live progress over the WebSocket, with callbacks | - |
| [05_batch_submission.py](05_batch_submission.py) | Submitting many workflows at once | - |
| [07_ollama_llm.py](07_ollama_llm.py) | An LLM task with Ollama (uses `$OLLAMA_MODEL`, else qwen3.5:4b, else the first installed model) | Ollama with a model |
| [08_timer_tasks.py](08_timer_tasks.py) | Delays with timer tasks | - |
| [10_vllm_llm.py](10_vllm_llm.py) | LLM tasks with vLLM | vLLM server on port 8001 |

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
