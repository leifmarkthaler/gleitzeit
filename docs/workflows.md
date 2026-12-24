# Workflow definitions

The reference for writing a workflow in YAML (or JSON): every field, how tasks
refer to each other's results, the statuses a run and its tasks go through, and
what is checked when a workflow is submitted. The Python API builds the same
definitions - see [PYTHON_API.md](PYTHON_API.md).

## A complete example

```yaml
name: weather-report
description: Fetch a forecast, summarise it, store the summary
tasks:
  - name: fetch
    type: http
    params:
      url: https://api.open-meteo.com/v1/forecast
      params: {latitude: 52.5, longitude: 13.4, daily: temperature_2m_max}
    retry: {max_attempts: 5, backoff: exponential, delay: 2}

  - name: summarise
    type: python
    depends_on: [fetch]
    timeout: 60
    params:
      inputs: {temps: "${fetch.daily.temperature_2m_max}"}
      code: |
        temps = inputs["temps"]
        result = {"max": max(temps), "days": len(temps)}

  - name: store
    type: shell
    depends_on: [summarise]
    params:
      command: sh
      args: [-c, "cat >> forecasts.jsonl"]
      stdin: ${summarise}
```

`gleitzeit submit weather.yaml` (or `POST /workflows/submit`) starts a run.
`fetch` runs first; `summarise` gets the list of temperatures from its result;
`store` appends the summary (a dict, written as JSON) to a file.

## Workflow fields

| Field | Default | |
|---|---|---|
| `name` | required | The run's name (UI, `gleitzeit workflow list`, `${workflow.name}`) |
| `description` | `""` | Free text |
| `version` | `1.0.0` | Free text, stored with the run |
| `tasks` | - | Required: a list of at least one task |
| `result` | the leaves | What the run returns: `${task}`, `${task.field}` or a mapping of them - [reports](features/reports.md) |

Nothing else is allowed at the top level - another field is an error (see
[Validation](#validation)). A definition may also be wrapped in a top-level
`workflow:` mapping. The run's id is not part of the definition: the API
generates one, or takes `workflow_id` from the submit request (an id that is
already used is refused with 409).

## Task fields

| Field | Default | Rules |
|---|---|---|
| `name` | required | Letters, digits, `_` and `-`, not starting with `-`; unique in the workflow. What `depends_on`, `${name...}`, `inputs["name"]`, the UI and the API use. `id:` is an error - a task has only a name; a label goes into `description` |
| `description` | `""` | Free text |
| `type` | `python` | Which handler runs the task - see [Task types](#task-types) |
| `method` | the type's default | The handler's operation, e.g. `http/post`, `validation/gate`. Must belong to the type's protocol |
| `protocol` | from `type` | E.g. `http/v1`. Overrides `type`; with `protocol:` always write `method:` as well |
| `params` | `{}` | The handler's parameters. Required ones must be there, unknown ones are an error (with a did-you-mean hint) |
| `depends_on` | `[]` | Names of tasks that must finish first (alias: `dependencies`). Unknown names and cycles are errors |
| `timeout` | the handler's configured default, else 300 | Seconds, 1 to 3600 - see [Timeouts and retries](#timeouts-and-retries) |
| `retry` | 3 attempts, exponential backoff | See [Timeouts and retries](#timeouts-and-retries) |
| `join` | `all_succeeded` | When the task may run, given how its dependencies ended - [join rules](patterns/join_rules.md). Needs `depends_on` |
| `optional` | `false` | `true`: a failure of this task does not fail the run if no task depends on it |
| `cancel_remaining` | `false` | With `join: first_succeeded` or `{min_succeeded: N}`: cancel the dependencies still running once the join is met |
| `replay` | - | `always`: the task runs in every replay of the run, instead of being reused - for a step whose output depends on something outside its recorded input ([replay](features/replay.md)). Only `always` is accepted |
| `map` | - | Run the task once per item of a list - [map](patterns/map.md) |
| `max_items` | 100 | With `map`: the most items allowed, 1 to 1000 |

A **map with a body** (`map:` plus `tasks:` - several tasks per item) has the
fields `name`, `description`, `depends_on`, `map`, `max_items`, `tasks`,
`join`, `cancel_remaining`, `optional`, `replay`. Put `type`, `params`,
`timeout` and `retry` on the body's tasks.

A **loop task** has `name`, `description`, `depends_on`, `optional` and
`loop:` (with `tasks`, `max_iterations`, `until`, `on_limit`, `start`) - see
[loops](patterns/loop.md). `join`, `map` and `cancel_remaining` are not
supported on a loop task.

There is no `condition:` or `when:` field: a task runs or not depending on
other tasks' results through validation tasks - see
[branching](patterns/branching.md).

## Task types

| `type` (aliases) | Runs | Default `method` | Other methods |
|---|---|---|---|
| `python` (`py`, `script`) | Python code in a fresh process - [python](handlers/python.md) | `python/execute` | `python/eval` |
| `shell` (`cli`, `command`) | A program, without a shell - [shell](handlers/shell.md) | `shell/exec` | |
| `http` (`rest`, `api`) | An HTTP request - [http](handlers/http.md) | `http/get` | `http/post`, `http/put`, `http/patch`, `http/delete` |
| `ollama` (`llm`) | A model served by Ollama - [ollama](handlers/ollama.md) | `ollama/generate` | `ollama/chat`, `ollama/embeddings`, `ollama/list_models`, `ollama/pull_model` |
| `vllm` | A model served by vLLM - [vllm](handlers/vllm.md) | `vllm/completions` | `vllm/chat`, `vllm/models` |
| `openai` | Any OpenAI-compatible service: Gemini / Gemma 4, OpenAI, vLLM, ... - [openai](handlers/openai.md) | `openai/chat` | `openai/models` |
| `validation` (`condition`, `gate`, `assert`) | Checks conditions; decides whether dependents run - [validation](handlers/validation.md) | `validation/evaluate` | `validation/assert`, `validation/gate` |
| `signal` (`event`, `sync`) | Waits for or sends a signal - [signals](features/signals.md) | `signal/wait` | `signal/wait_any`, `signal/wait_all`, `signal/send`, `signal/broadcast` |
| `timer` (`sleep`, `delay`, `schedule`) | Waits for a time - [timers](features/timers.md) | `timer/sleep` | `timer/wait_until`, `timer/schedule` |
| `file` (`file_load`, `file_list`) | Reads files | `file/load` | `file/load_multiple`, `file/list`, `file/exists`, `file/metadata` |
| `json` | JSON tools: repairs almost-valid JSON, checks JSON against a schema - [json](handlers/json.md) | `json/repair` | `json/validate` |
| `kev` | Kev, a decision model with calibrated probabilities - [kev](handlers/kev.md) | `kev/decide` | `kev/permute`, `kev/models` |
| `pubmed` | PubMed and PMC - [pubmed](handlers/pubmed.md) | `pubmed/search` | `pubmed/summary`, `pubmed/abstract`, `pubmed/fulltext` |
| `openalex`, `arxiv`, `crossref` | Scholarly sources in one record format - [academic](handlers/academic.md) | `<type>/search` | `openalex/work`, `arxiv/paper`, `arxiv/pdf`, `crossref/work` |
| `academic` | One search across the sources (merged); a publication looked up and checked - [academic](handlers/academic.md) | `academic/search` | `academic/lookup` |

An alias picks the protocol, not the method: `type: gate` runs
`validation/evaluate`, `type: schedule` runs `timer/sleep`. Write `method:`
for anything but the default.

## Dependencies and references

A task runs when the tasks in its `depends_on` have completed (or as its
[join rule](patterns/join_rules.md) says). It can use their results in its
`params`:

| Write | Means |
|---|---|
| `${fetch}` | `fetch`'s whole result |
| `${fetch.daily.temperature_2m_max}` | A field of it (a path of keys) |
| `${search.hits.0}`, `${search.hits.-1}` | A list position (negative from the end) |
| `${workflow.id}`, `${workflow.name}` | The run's id and name (any other `${workflow.x}` is an error) |
| `$${HOME}` | The text `${HOME}` - not a reference |

- A parameter that is **exactly one reference** gets the value with its type
  (a dict, a list, a number): `stdin: ${summarise}`, `inputs: {temps: "${fetch.daily}"}`.
  A reference inside longer text becomes text; a non-string value is written
  as JSON.
- A task may only refer to tasks it depends on, directly or through other
  dependencies - otherwise validation asks for `depends_on`. A task cannot
  refer to itself.
- `${name}` where `name` is no task of the workflow is left as it is (shell
  variables, Python f-strings); validation warns, in case it is a typo.
- **Data never goes into code.** A reference to a task's data - `${task...}`,
  a map's `${item}`, a loop's `${previous}` - is refused in the parameters
  that are code: a Python task's `code`, `python/eval`'s `expression`, a
  shell task's `command` (the program) and a validation's `conditions` /
  `custom_logic`. Spliced in as text, a fetched page or a model's answer
  would become part of the program. Pass it as data instead: `inputs: {x:
  "${fetch.body}"}` (Python - `inputs['x']`), `args` (shell), `context`
  (validation). `${item_index}`, `${iteration}` and `${workflow.*}` are
  allowed there (since 0.5.7).
- **What a reference puts in is data, never a reference.** A result, a map
  item or a loop's `${previous}` that contains `${...}` text - a document
  about Gleitzeit, a model's answer - is passed on as that text; it is not
  resolved. Only what you write in the workflow is.
- A reference that cannot be resolved when the task starts - no such field, or
  the task has no result - fails the task with `[TASK_PARAMETER_ERROR]`
  instead of running it with the `${...}` text. Not retried.
- `${fetch.result.x}` is the same as `${fetch.x}` when the result has no key
  `result`.

**`inputs`:** every task also gets `params.inputs`, a dict with the results of
its dependencies that **completed**, keyed by their names
(`inputs["fetch"]`). Keys you set in `inputs` yourself are kept - they win
over the injected result of a dependency with the same name. A task with a
`join` rule also gets `inputs["_join"]`: its dependencies' names grouped by
their status when it started (`{"completed": [...], "failed": [...]}`).
Python tasks read `inputs` directly; for the others it is ignored.

In a map, `${item}`, `${item.field}` and `${item_index}` are the current
element and its position; in a loop body, `${previous}` and `${iteration}`.
Large values (above 64 KB) are stored once and passed by reference -
handlers always receive the value.

## Timeouts and retries

`timeout` is the task's limit in seconds, 1 to 3600 (a fraction is rounded
up). Without it the task gets
its handler's configured default from `gleitzeit.yaml`
(`handlers.python.config.default_timeout`, `handlers.shell.config.default_timeout`,
`handlers.ollama.config.timeout`, `handlers.vllm.config.timeout`,
`handlers.openai.config.timeout`), else 300.
Python and shell tasks are killed at the timeout; Ollama and vLLM requests
are cancelled. For every task, an attempt that can no longer end is reported
as lost and retried: once its worker is gone (60 s after its last heartbeat),
or, under a live worker, still running 60 s past the longer of its time limit
and one hour ([recovery](features/recovery.md#lost-task-attempts)). Longer
waits - for a person, for a time - are [signal](features/signals.md) or
[timer](features/timers.md) tasks; they are not bound by `timeout`. An HTTP
request has its own limit, `params.timeout` (default 30 s).

```yaml partial
retry:
  max_attempts: 5          # attempts in total (default 3)
  backoff: exponential     # exponential (default, with random jitter) | linear | fixed
  delay: 2                 # seconds (default 1)
  max_delay: 60            # cap (default 30)
  multiplier: 2            # growth per attempt (default 2)
  jitter: true             # exponential only: random delays up to the computed one (default true)
```

Only transient errors are retried - timeouts, network errors, HTTP 5xx,
lost attempts. An error in the task's code or parameters, or a program's
non-zero exit code, fails the task at once. Keys and values inside `retry:`
are checked at submit like the task's fields. Details:
[retries](features/retries.md).

## JSON answers

A task whose answer is text - `ollama` (generate, chat), `openai`, `vllm`,
`shell` - can ask for its answer as JSON. The server finds the JSON in the
answer and checks it is valid:

```yaml partial
- name: critique
  type: ollama
  params:
    model: qwen3.5:4b
    prompt: "Review ... Answer as JSON with approved and fixes."
    extract: json
    invalid_json: {retry: 2}     # or: fail (the default)
```

- The text is `response` for model tasks, `stdout` for shell tasks. The JSON
  may stand alone, in a ```` ```json ```` fence or with text around it; it is
  added to the result as `json` - `${critique.json.approved}`. Several JSON
  values in one answer count as no valid JSON (which one is meant is
  unclear), and so does an object that is broken - a part of it is never
  taken for the answer.
- No valid JSON in the answer: `invalid_json: fail` (the default) fails the
  task at once; `invalid_json: {retry: n}` (n from 1 to 10) asks again up to
  n times - a `prompt` or `messages` gets a note that the last answer was not
  valid JSON; a shell program runs again as it is.
- Every attempt is recorded with its raw answer (`GET
  /tasks/{id}/attempts`: status `invalid_json`, `answer`, the parser's
  error). After the last one the task fails with `[TASK_RESULT_INVALID] no
  valid JSON after n attempts` - and is not run again by the task's
  `retry:`, which is for transient failures (a timeout, a provider that is
  down), not for what a model answered.
- Only that the answer *is* JSON is checked here - whether it has the
  fields and values it should is a step of its own:
  [json/validate](handlers/json.md) (a JSON Schema), a Python task, or a
  reviewing model.

For a program that writes JSON as its output, a shell task's `parse: json`
is stricter: stdout must be JSON as a whole, no retry.

Extracting never repairs. For almost-valid JSON - a trailing comma, single
quotes, `True` - a [json/repair](handlers/json.md) task does, as a step of
its own: the run shows what it changed.

## Files

What a task produces besides its result - a PDF, an image, a table - is a
file of the run: Python and shell tasks write into their output folder
(`output_dir`, `$GLEITZEIT_OUTPUT_DIR`), an HTTP task keeps its answer with
`save_as`. A task after it reads them with `files:`:

```yaml
name: download-and-measure
tasks:
  - name: fetch
    type: http
    params:
      url: https://www.python.org/static/img/python-logo.png
      save_as: logo.png

  - name: measure
    type: python
    depends_on: [fetch]
    params:
      files: ["fetch/*.png"]
      code: |
        import os
        result = {os.path.basename(p): os.path.getsize(p) for p in input_files}
```

Each file is stored once by its SHA-256 and recorded with the task that wrote
it and the tasks that read it. Model tasks see images with `images:`; HTTP
tasks send files with `body_file` / `files`. Everything else:
[files](features/files.md).

## Join rules, map, loops, branching

**Join rules.** `join:` lets a task run although some dependencies failed or
were skipped: `all_done`, `any_succeeded`, `first_succeeded`,
`{min_succeeded: N}`; `optional: true` makes a task's failure harmless.
[join_rules.md](patterns/join_rules.md)

**Map.** `map: ${task}` (or a literal list) runs the task once per item, in
parallel, and collects the results in item order; with `tasks:` each item
runs a small chain. [map.md](patterns/map.md)

**Loops.** `loop:` repeats a body of tasks until an `until` expression holds,
at most `max_iterations` times; each iteration is new tasks.
[loop.md](patterns/loop.md)

**Branching.** Validation tasks decide at run time which tasks run: a false
condition skips the tasks that depend on it, a gate enables and disables
tasks by name, and `any_succeeded` merges the branches again.
[branching.md](patterns/branching.md)

Maps and loops nest inside each other's bodies, up to 3 levels.

## Statuses

A run:

| Status | |
|---|---|
| `submitted`, `loaded`, `pending` | Accepted, being validated and set up |
| `running` | Tasks are running |
| `waiting` | Only signal waits are open (e.g. for an approval) |
| `scheduled` | Only timers are open |
| `paused` | Paused |
| `completed` | Every task completed |
| `completed_with_skips` | Some tasks were skipped (validation, gate) or cancels were absorbed - nothing failed |
| `completed_with_warnings` | A loop ended at its `max_iterations` without meeting its `until` (`on_limit: complete`) - nothing failed |
| `completed_with_failures` | Some tasks failed, every failure was absorbed by a join rule or `optional` |
| `failed` | A failure was not absorbed, a task was blocked, or the definition was invalid |
| `cancelled` | The run, or a task nothing absorbed, was cancelled |

A run reads `running` (or `waiting`, `scheduled`) from the moment its state
is written, a moment before its first tasks are sent: for that moment its
in-flight counters are 0 and every task is pending. A run cancelled in that
moment can still have its first task sent, which moves its counters (one
running, one fewer pending) although it stays `cancelled`; the task does not
start.

`completed`, `completed_with_skips` and `completed_with_warnings` count as
success; `completed_with_failures` does not (`Run.ok` is false in the Python API).

A task:

| Status | |
|---|---|
| `pending` | Waiting for its dependencies |
| `running` | Dispatched to a worker, or running |
| `queued` | Waiting in Gleitzeit for a slot of a model endpoint with `max_concurrent` ([Ollama](handlers/ollama.md), [OpenAI](handlers/openai.md)); `running` once it has one |
| `scheduled` | A timer task waiting for its time, or a task waiting for its next retry |
| `waiting` | A signal task waiting for its signal |
| `mapping`, `looping` | A map / loop task waiting for the tasks it added |
| `completed` | Done, with a result |
| `failed` | Failed after its retries |
| `skipped` | Not run: a validation was false, a gate disabled it, or a dependency was skipped |
| `blocked` | Not run: a dependency failed or was blocked, or a validation with `on_failure: block` was false |
| `cancelled` | Cancelled (by a request, `cancel_remaining`, or with its run) |

What a run looks like over time, task by task: [run history](features/run_history.md).

## Validation

Every definition is checked before anything runs:

- **Fields.** Unknown workflow or task fields are errors, with a suggestion:
  `Task b: 'depend_on' is not a field - did you mean depends_on?`. `id:` on a
  task is an error (`write name: ...`).
- **Names.** The workflow has a name. Every task has a valid name; no name is used twice (body task
  names of maps and loops are unique in the whole run as well).
- **Types and parameters.** The type or protocol exists, the method belongs to
  it, required parameters are there, unknown parameters are errors with a hint
  (`unknown parameter 'cod' for python/execute - did you mean 'code'?`). A
  `method` inside the params of an HTTP task is an error (the HTTP verb is the
  task's `method:`).
- **Graph.** Dependencies exist, there are no cycles, every `${task...}`
  reference has a matching `depends_on`, `${workflow.x}` is `id` or `name`.
- **Values.** `timeout` 1-3600, join rules (and `min_succeeded` at most the
  number of dependencies), `optional` / `cancel_remaining` true or false, map
  and loop rules (`max_items`, `max_iterations`, `until`, `on_limit`, a single
  final body task, nesting depth). The first item of every map and the first
  iteration of every loop are checked like ordinary tasks.
- **Warnings** (the workflow still runs): `${name}` that is no task; a tolerant
  join with `${dep...}` references in its params (that dependency may have no
  result - read `inputs` instead); `cancel_remaining` that may cancel a
  dependency another task needs too.

Where it runs:

- `POST /workflows/validate` with `{"workflow": {...}}` - answers `valid`,
  `errors`, `warnings` (and a `summary`) without submitting. See [api.md](api.md).
- At submit: the loader validates every run. An invalid definition ends the
  run `failed`, with the errors as its error. `POST /workflows/submit` itself
  only enqueues the definition.

There is no `gleitzeit validate` command.

## Limits

| Limit | Default | Set with |
|---|---|---|
| Tasks per run, including the tasks maps and loops add | 10000 | `GLEITZEIT_MAX_TASKS_PER_WORKFLOW` |
| Items per map | 100 (`max_items`), at most 1000 | `max_items:` |
| Iterations per loop | `max_iterations`, at most 100 | `max_iterations:`; the 100: `GLEITZEIT_MAX_LOOP_ITERATIONS` |
| Graph versions per run (each loop iteration, map expansion, added tasks is one) | 200 | `GLEITZEIT_MAX_COMMITS_PER_RUN` |
| Nesting of maps and loops | 3 levels | - |
| Task timeout | 3600 s | - |
| A single task result | 50 MB | `storage.max_value_mb` |
| Workflow files the loader reads from a path | 100 MB, any directory | `GLEITZEIT_MAX_WORKFLOW_SIZE_MB`, `GLEITZEIT_ALLOWED_PATHS` (comma-separated prefixes) |

A map with more items than its `max_items`, or a map or loop that would push
the run past its task limit, fails at run time with a message naming the
numbers. Definitions sent through the API, the CLI or the Python API are
inline and not subject to the file limits. See also
[configuration.md](configuration.md).
