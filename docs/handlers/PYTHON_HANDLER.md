# Python Handler

Runs Python code as a task (`type: python`).

```yaml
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

## What the code sees and returns

- `inputs` - a dict with the results of the task's dependencies, keyed by their
  task name (`inputs["load"]`).
- The task's result is the value of the variable `result` (or `output`); if
  neither is set, the result is `None`. Any JSON-serializable value works,
  including `0`, `False` and `[]`.
- `print()` output does not change the result; stdout/stderr are stored in the
  task's metadata.
- The code runs as one module: functions it defines can call each other.
- An exception fails the task and is **not retried** - retries are for transient
  errors such as network failures (see [retry_mechanism.md](../retry_mechanism.md)).
- `timeout` on the task (default 300s) kills the task's process.
- `python/eval` evaluates an expression with `context` as its variables:
  `{type: python, method: python/eval, params: {expression: "a + b", context: {a: 1, b: 2}}}`.

## Execution modes and security

Every task runs in a fresh process; the mode decides where. Configure it in
`gleitzeit.yaml`:

```yaml
handlers:
  python:
    execution:
      mode: subprocess        # or: container
      container:
        image: gleitzeit:0.1.3
        network: none         # "none" = no network; e.g. "bridge" to allow it
        memory: 512m
        cpus: 1.0
        pids_limit: 128
```

| | `subprocess` (default) | `container` |
|---|---|---|
| Use for | **trusted** code (your own workflows) | **untrusted** code |
| Runs as | the worker's user, on the worker's machine | unprivileged user in a fresh Docker container |
| Files | everything the worker's user can access | read-only root filesystem; `/tmp` only |
| Network | yes | none, unless `network` is set |
| Worker secrets (Redis URL, API keys in the environment) | not passed on - only `PATH`, `HOME`, `USER`, `LANG`, `TMPDIR`, `TZ` and the task's own `env` | not passed on |
| Limits | timeout | timeout, memory, CPU, number of processes |
| Needs | nothing | Docker and the `gleitzeit` image (`docker compose -f docker/docker-compose.yml build`) |

`subprocess` is **not a sandbox**: task code can do anything the worker's user
can. Only run code you trust in this mode, and make sure only trusted users can
submit workflows.

`container` mode fails the task if Docker or the image is unavailable - it never
falls back to running the code on the host.
