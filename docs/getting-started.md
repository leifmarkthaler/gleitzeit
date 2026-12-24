# Getting started

Install Gleitzeit, start it, and run a first workflow - as a YAML file and as
Python functions. About ten minutes.

## Install

Gleitzeit needs Python 3.11+ and a Redis server.

```bash
pip install gleitzeit

# Redis, if none is running (check: redis-cli ping -> PONG)
brew install redis && brew services start redis          # macOS
sudo apt install redis-server                             # Debian / Ubuntu (starts it)
docker run -d --name redis -p 127.0.0.1:6379:6379 redis:7-alpine    # anywhere with Docker
```

Redis has no authentication here: the Docker line publishes it on this
machine only (`127.0.0.1`). Keep Redis off other networks
([authentication](authentication.md)).

No Python at hand? The Docker setup runs Gleitzeit, Redis and RustFS (the
archive) in containers - see [deployment.md](deployment.md).

## Start it

```bash
gleitzeit serve
```

This starts, on this machine, the API on port 8000, the web UI on port 8004
and all workers. The API and the UI listen on all network interfaces by
default (`0.0.0.0`), so other machines can reach them; to keep them on this
machine, start with `--api-host 127.0.0.1 --ui-host 127.0.0.1` or set the
hosts in `gleitzeit.yaml` ([configuration.md](configuration.md)). Ctrl+C
stops everything (`gleitzeit stop` does it from another terminal). Useful
options: `--redis-url`, `--api-port` / `--ui-port`, `--no-ui`,
`--workers-only` (more machines, see [deployment.md](deployment.md)). All
options: [cli.md](cli.md).

## The API token

Every API request and the UI login need the API token. `gleitzeit serve`
creates one on first start; print it with:

```bash
gleitzeit token
```

The CLI and the Python client on the same machine find it themselves. From
another machine, pass it (`api_key=`, `X-API-Key`). Details:
[authentication.md](authentication.md).

## A first workflow in YAML

`hello.yaml`:

```yaml
name: hello
tasks:
  - name: numbers
    type: python
    params:
      code: result = list(range(10))

  - name: total
    type: python
    depends_on: [numbers]
    params:
      code: result = sum(inputs["numbers"])

  - name: say
    type: shell
    depends_on: [total]
    params:
      command: echo
      args: ["the total is ${total}"]
```

```bash
gleitzeit submit --show-result hello.yaml
```

```text
   status: completed
   - numbers: completed
   - say: completed
   - total: completed

── say ──
the total is 45
```

What it says:

- Every task has a `name`, a `type` (here `python` and `shell`) and `params`
  for that type. A Python task sets `result`; that is the task's result.
  Python and shell tasks run code and programs on the worker machines, as the
  user the workers run as (Python tasks in `mode: container` in a container
  there): whoever holds the API token can submit them, so
  keep the token as you would a login to those machines
  ([authentication](authentication.md)).
- `depends_on` sets the order. A task gets the results of its dependencies
  in `inputs`, by task name.
- `${total}` inside params inserts another task's result (`${task.field}` a
  field of it). Tasks without a dependency between them run in parallel.

`--wait` waits and shows the task statuses, `--show-result` also prints the
result of the last tasks. Without either, `submit` prints the run's id
(`workflow-...`) and returns. Every field of a definition: [workflows.md](workflows.md).

## Watch it

The web UI at http://localhost:8004 (log in once with the token) shows every
run with its tasks, and for each task its result or error and its attempts.

From the command line:

```bash
gleitzeit workflow list                  # recent runs, newest first
gleitzeit workflow status <workflow id>  # one run and its tasks
```

A run ends `completed`, `completed_with_skips` (a check skipped a branch),
`completed_with_warnings` (a loop reached its limit without meeting its `until`),
`completed_with_failures` (a join rule tolerated a failure), `failed` or
`cancelled`. While it waits for a signal it is `waiting`.

If a definition is invalid (a misspelled field, a duplicate task name), the run
fails at once without running a task; the reason is the `error` field of
`GET /workflows/<id>` (in Python: `run.errors`). To check a definition before
submitting it, use `POST /workflows/validate` ([api.md](api.md)).

## A first workflow in Python

The same workflow as Python functions ([PYTHON_API.md](PYTHON_API.md)):

```python
import gleitzeit
from gleitzeit import shell

@gleitzeit.task
def numbers():
    return list(range(10))

@gleitzeit.task
def total(values):
    return sum(values)

@gleitzeit.workflow
def hello():
    t = total(numbers())                        # numbers' result goes into total
    shell("echo", f"the total is {t}", name="say")

run = hello.run()                               # submit, wait, collect
print(run.status)                               # completed
print(run["total"])                             # 45
print(run["say"].stdout)                        # the total is 45
```

`@gleitzeit.task` functions run on a worker, not in your script. Calling them
inside the workflow function only records the graph - `hello.to_yaml()` shows
the definition it builds. The run is in the UI like any other.

To submit a definition as a dict, read statuses and results, or follow events,
use the client: [CLIENT_GUIDE.md](CLIENT_GUIDE.md).

## Next steps

- [workflows.md](workflows.md) - every field of a workflow definition
- [PYTHON_API.md](PYTHON_API.md) - map, loops, races, quorums, approvals in Python
- Patterns: [join rules](patterns/join_rules.md), [map](patterns/map.md),
  [loops](patterns/loop.md), [branching](patterns/branching.md)
- [features/signals.md](features/signals.md) - wait for a person:
  `gleitzeit signal send <workflow id> <name> --payload '{...}'`
- [features/replay.md](features/replay.md) - resume a failed run, replay a
  finished one
- [examples/](../examples/README.md) in Python, and the workflow files and
  agent patterns in [examples/yaml/](../examples/yaml/README.md)
- All documentation: [README.md](README.md)

## Troubleshooting

- **401 Unauthorized**: the token is missing or wrong. `gleitzeit token`
  prints the one this machine uses; a client on another machine needs it.
- **A run stays `submitted` or `pending`**: are the workers running?
  `gleitzeit ps`, and `gleitzeit logs` for their logs.
- **Redis not reachable**: `redis-cli ping`; `gleitzeit serve --redis-url
  redis://host:6379`.
