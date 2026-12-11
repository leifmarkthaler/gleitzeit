# Python handler

Runs Python code as a task (`type: python`; also `py`, `script`), each task in
a fresh process. The task fields are in [workflows.md](../workflows.md).

```yaml
name: python-example
tasks:
  - name: load
    type: python
    params:
      code: |
        result = {"rows": [1, 2, 3]}

  - name: total
    type: python
    depends_on: [load]
    params:
      code: |
        def add(xs):
            return sum(xs)
        print("summing", len(inputs["load"]["rows"]), "rows")
        result = add(inputs["load"]["rows"])
```

## Methods and parameters

| Method | Parameters | |
|---|---|---|
| `python/execute` (default) | `code` (required), `inputs`, `env`, `files` | Runs `code` (`files`: files of the run it reads - [below](#files)) |
| `python/eval` | `expression` (required), `context` | Evaluates one expression with `context` as its variables |

| Parameter | |
|---|---|
| `code` | The Python code. It runs as one module: functions it defines can call each other |
| `inputs` | Values for the code, as `inputs[...]`. Filled in with the results of the task's dependencies; keys you set yourself win (`inputs: {doc: "${item}"}`) |
| `env` | Extra environment variables for the process |
| `expression`, `context` | For `python/eval`: `{type: python, method: python/eval, params: {expression: "a + b", context: {a: 1, b: 2}}}` |

`params.timeout` is accepted but has no effect - use the task's `timeout`.

## What the code sees and returns

- `inputs` - a dict with the results of the task's dependencies that
  completed, keyed by their task names (`inputs["load"]`), plus the keys set in
  `params.inputs`. A task with a `join` rule also gets `inputs["_join"]`
  ([join rules](../patterns/join_rules.md#inputs)).
- The task's result is the value of the variable `result` (or `output`); if
  neither is set, the result is `None`. Any JSON-serializable value works,
  including `0`, `False` and `[]`; anything else fails the task
  (`Result is not JSON serializable`).
- `print()` output does not change the result; stdout and stderr (the last
  64 KB of each) are stored in the task's metadata.
- Pass values from other tasks through `inputs`, not into the code text with
  `${...}`: a whole reference in `inputs` keeps its type, and strings need no
  quoting.

## Timeout, errors and retries

- The task's `timeout` (default `handlers.python.config.default_timeout`,
  else 300 s) kills the process and everything it started -
  `[TASK_TIMEOUT]`, retried as configured. When the task ends, processes it
  started and did not wait for end with it (not one that left the process
  group with `setsid` - which cannot hold the task either: its output is read
  for at most 2 s after the task's process ended).
- An exception in the code fails the task with `Python execution failed:
  <ExceptionType>: <message>` (the traceback in the error data) and is **not
  retried** - retries are for transient errors
  ([retries](../features/retries.md)).

## Execution modes and security

Every task runs in a fresh process; the mode decides where. Configure it in
`gleitzeit.yaml`:

```yaml
handlers:
  python:
    execution:
      mode: subprocess        # or: container
      container:
        image: gleitzeit:<version>   # default: the installed Gleitzeit version
        network: none         # "none" = no network; e.g. "bridge" to allow it
        memory: 512m
        cpus: 1.0
        pids_limit: 128
    config:
      default_timeout: 300    # seconds, for tasks without timeout:
```

| | `subprocess` (default) | `container` |
|---|---|---|
| Use for | **trusted** code (your own workflows) | **untrusted** code |
| Runs as | the worker's user, on the worker's machine | unprivileged user in a fresh Docker container |
| Files | everything the worker's user can access | read-only root filesystem; `/tmp` only (64 MB) |
| Network | yes | none, unless `network` is set |
| Worker secrets (Redis URL, API keys in the environment) | not passed on - only `PATH`, `HOME`, `USER`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`, `TZ` and the task's own `env` | not passed on - only the task's `env` |
| Limits | timeout | timeout, memory, CPU, number of processes |
| Needs | nothing | Docker and the `gleitzeit` image (`docker compose -f docker/docker-compose.yml build`) |

`subprocess` is **not a sandbox**: task code can do anything the worker's user
can. Only run code you trust in this mode, and make sure only trusted users can
submit workflows.

`container` mode fails the task if Docker or the image is unavailable - it never
falls back to running the code on the host.

## Files

`output_dir` (and `GLEITZEIT_OUTPUT_DIR`) is an empty folder for the task's
attempt: files written there are kept as files of the run - stored by their
hash, shown in the UI's Files tab ([files](../features/files.md)). In
container mode it is mounted at `/output`.

`files: ["fetch/*.pdf"]` gives the task files of tasks before it:
`input_dir`/<task>/<name> (`GLEITZEIT_INPUT_DIR`), their paths in
`input_files`; in container mode read-only at `/input`.

