# Workflow files

Workflows as YAML, for `gleitzeit submit` - the same as the Python examples
in [..](../README.md), written as data. Start Gleitzeit first (`gleitzeit
serve`), then:

```bash
gleitzeit submit --show-result examples/yaml/files.yaml
```

Every field: [docs/workflows.md](../../docs/workflows.md).

## Data and tools

| Workflow | Shows | Needs |
|---|---|---|
| [files.yaml](files.yaml) | Files of a run: a task writes files (`output_dir`), Python and shell tasks read them (`files:`), a download kept as a file (`save_as`) - in the UI with who wrote and read each one | internet (the download) |
| [json_answers.yaml](json_answers.yaml) | A model's answer as data: the JSON found on the server (`extract: json`, asked again if missing), checked against a schema (`json/validate`), almost-JSON repaired (`json/repair`) | Ollama + `qwen3.5:4b` |
| [research.yaml](research.yaml) | A PubMed search, open-access full texts as files and a step reading them; one search across OpenAlex, arXiv and Crossref; a publication looked up and checked | internet |
| [http.yaml](http.yaml) | HTTP: GET, POST, PUT, PATCH, DELETE in parallel, authentication, an expected 401, `extract_path`, a shared rate limit, a download uploaded again (`save_as`, `body_file`) | internet |
| [validation.yaml](validation.yaml) | Validation tasks decide what runs: `evaluate` skips, `assert` fails the run, `gate` picks among the tasks after it | - |
| [signals.yaml](signals.yaml) + [signal_consumer.yaml](signal_consumer.yaml) | Signals within a run and between runs (broadcast and reply) | submit the consumer first - see the file |
| [claude_text.yaml](claude_text.yaml) | `shell` tasks: write and edit a text with the Claude Code CLI | Claude Code CLI |

## Agent patterns

Each with the Claude Code CLI (Haiku, `--tools ""`: text only) and a twin for
a local model - `*_local.yaml`, Ollama with `qwen3.5:4b`. The same patterns in
Python: [local_models.py](../local_models.py).

| Workflow | Pattern | Built from |
|---|---|---|
| [fan_out.yaml](fan_out.yaml) ([local](fan_out_local.yaml)) | one agent per item, results in order | `map`, `join: all_done` |
| [race.yaml](race.yaml) ([local](race_local.yaml)) | ask several, first answer wins, stop the rest | `map`, `first_succeeded`, `cancel_remaining` |
| [vote_local.yaml](vote_local.yaml) | independent judgements, all counted, strict majority | `map`, `all_done`, a counting task |
| [reflection_loop.yaml](reflection_loop.yaml) ([local](reflection_loop_local.yaml)) | critique and revise until approved, at most 3 times - the workflow decides "approved" | `loop` with a routed body, `until` |
| [router.yaml](router.yaml) ([local](router_local.yaml)) | classify, run only the matching branch, merge | validation `on_failure: skip`, `any_succeeded` |
| [human_approval.yaml](human_approval.yaml) ([local](human_approval_local.yaml)) | a person approves before it continues | `signal/wait`, `gleitzeit signal send` |
| [planner.yaml](planner.yaml) ([local](planner_local.yaml)) | an agent plans the subtasks, a worker agent per subtask, a summary | a plan task, `map` |
| [answer_and_review.yaml](answer_and_review.yaml) ([local](answer_and_review_local.yaml)) | per question a draft, then critique and revise - several steps and a loop per item | `map` with `tasks:`, a `loop` in the body |
| [dynamic_planner.yaml](dynamic_planner.yaml) ([local](dynamic_planner_local.yaml)) | the agent adds tasks to its own run - the escape hatch | `${workflow.id}`, `client.add_tasks` |
| [agent_loop.yaml](agent_loop.yaml) ([local](agent_loop_local.yaml)) | each round the model picks a tool or answers; the tool runs as its own task | `loop` with a routed body - what `gz.agent` builds |

```bash
gleitzeit submit --show-result examples/yaml/fan_out.yaml
gleitzeit submit --show-result --timeout 600 examples/yaml/reflection_loop_local.yaml

# human approval: submit, then approve when it waits
gleitzeit submit examples/yaml/human_approval.yaml
gleitzeit workflow status <run id>        # status: waiting
gleitzeit signal send <run id> approve-post --payload '{"approved": true, "note": "ok"}'
```

In the UI, the **History** of the reflection loop, the answer-and-review and
the dynamic planner shows each loop round and the tasks the planner added,
with author and time, verified.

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
- A key you set yourself in `inputs` is kept (`inputs: {plan: "${plan.stdout}"}`).
- One task per item of a list (`map:`), repeated steps (`loop:`), join rules,
  branching: [docs/patterns/](../../docs/README.md#patterns). A planner is
  usually a plan task and a map - fully declared, validated at submit; adding
  tasks at run time (dynamic_planner) is for when the agent must change the
  graph itself.
- Task types: [python](../../docs/handlers/python.md), [shell](../../docs/handlers/shell.md),
  [http](../../docs/handlers/http.md), [more](../../docs/README.md#handlers).
