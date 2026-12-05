# Gleitzeit

**Auditable agentic orchestration.**

Gleitzeit is a lightweight, distributed orchestration engine for building
transparent, reproducible and accountable agentic systems and conventional
workflows. It is designed with scientific research, healthcare and other
regulated AI applications in mind - but anyone who values control, simplicity
and transparency should enjoy using it.

Built on Redis, with a git-like run graph for replay and audit, and
S3-compatible storage for persistence.

**Version:** 0.2.0
**Python:** 3.11+
**License:** MIT

---

## What it does

- **Workflows as data.** A YAML file or a decorated Python function becomes the
  same definition: tasks (Python code, shell commands, HTTP requests, LLM
  calls, timers, signals, checks) and their dependencies. Tasks without a
  dependency between them run in parallel.
- **Join rules** decide when a task may run: after all of its dependencies,
  after any one, after N of them (a quorum), after the first (a race).
- **Map and loops:** one task - or a chain of tasks - per item of a list; a
  few steps repeated until a condition holds, at most N times. Both nest.
- **Signals and approvals:** a run waits for a person or another system.
- **Run history, replay, archive:** every run records its graph (also tasks
  added while it runs), each task's input and output, and each attempt. A
  failed run can be resumed after fixing the cause, any finished run replayed
  from a chosen task; finished runs are archived.

Workers keep no state of their own - it all lives in Redis - so more workers,
also on other machines, means more throughput.

## Install

With pip (Python 3.11+ and a running Redis):

```bash
pip install gleitzeit
gleitzeit serve              # API on :8000, web UI on :8004, all workers
```

With Docker only (no Python needed) - Gleitzeit, Redis and RustFS (the
archive) in containers, started and checked; it prints the URLs and the API
token:

```bash
curl -fsSL https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.2.0/scripts/install-docker.sh | sh
```

With the package installed, `gleitzeit docker init --up` writes the same setup
into `./gleitzeit-docker` and starts it. From source: `pip install -e .` (or
`uv sync`).

## Quick start

`hello.yaml`:

```yaml
name: hello
tasks:
  - name: numbers
    type: python
    params: {code: "result = list(range(10))"}
  - name: total
    type: python
    depends_on: [numbers]
    params: {code: "result = sum(inputs['numbers'])"}
```

```bash
gleitzeit submit --show-result hello.yaml        # prints 45
```

The same in Python:

```python
import gleitzeit

@gleitzeit.task
def numbers():
    return list(range(10))

@gleitzeit.task
def total(values):
    return sum(values)

@gleitzeit.workflow
def hello():
    total(numbers())            # numbers' result goes into total

run = hello.run()               # submit, wait, collect
print(run["total"])             # 45
```

Every run shows up in the web UI at http://localhost:8004 (log in with the
token `gleitzeit token` prints). More: [docs/getting-started.md](docs/getting-started.md).

## Features

| | |
|---|---|
| Workflow definitions: fields, `${task.field}` references, statuses | [docs/workflows.md](docs/workflows.md) |
| Workflows as Python functions, `gz.map`, `gz.loop`, `gz.first`, `gz.quorum`, `gz.approval`, `gz.when`, `gz.agent` | [docs/PYTHON_API.md](docs/PYTHON_API.md) |
| Join rules: `all_done`, `any_succeeded`, `{min_succeeded: N}`, `first_succeeded`, `optional` | [docs/patterns/join_rules.md](docs/patterns/join_rules.md) |
| Map: one task or a chain of tasks per item | [docs/patterns/map.md](docs/patterns/map.md) |
| Loops with a limit | [docs/patterns/loop.md](docs/patterns/loop.md) |
| Branching: run only the matching branch | [docs/patterns/branching.md](docs/patterns/branching.md) |
| Planner: an agent decides the subtasks, a worker per subtask | [docs/patterns/planner.md](docs/patterns/planner.md) |
| Agent loop: the model picks a tool each round until it answers (`gz.agent`) | [docs/patterns/agent.md](docs/patterns/agent.md) |
| Signals: wait for a person or another run | [docs/features/signals.md](docs/features/signals.md) |
| Timers | [docs/features/timers.md](docs/features/timers.md) |
| Retries of transient errors | [docs/features/retries.md](docs/features/retries.md) |
| Run history: tasks added to a running workflow | [docs/features/run_history.md](docs/features/run_history.md) |
| Replay, resume, attempts, lineage | [docs/features/replay.md](docs/features/replay.md) |
| Archive of finished runs | [docs/features/archive.md](docs/features/archive.md) |
| Live events | [docs/features/events.md](docs/features/events.md) |
| Task types: `python`, `shell`, `http`, `ollama`, `vllm`, `validation` | [docs/handlers/](docs/README.md#handlers) |
| Multi-agent examples: fan-out, race, vote, reflection, router, approval, planner | [examples/agentic/](examples/agentic/README.md) |

## Command line

| Command | Does |
|---|---|
| `gleitzeit serve` | start API, UI and workers on this machine (`--workers-only` on more machines) |
| `gleitzeit stop` | stop the services on this machine |
| `gleitzeit token` | print the API token |
| `gleitzeit submit FILE` | submit a workflow file (`--wait`, `--show-result`) |
| `gleitzeit workflow list` / `workflow status ID` | recent runs; one run and its tasks |
| `gleitzeit signal send ID NAME --payload '{...}'` | send a signal to a waiting run |
| `gleitzeit ps` / `gleitzeit logs` | running services; their logs |
| `gleitzeit worker list` / `worker stop ID` | workers; stop one |
| `gleitzeit docker init --up` | write and start a Docker setup |

All commands and options: [docs/cli.md](docs/cli.md).

## Security

One API token protects the API and the UI; whoever has it has full access
([docs/authentication.md](docs/authentication.md)). API and UI speak plain
HTTP - put a TLS proxy in front before exposing them beyond localhost, and keep
Redis private. Python and shell tasks run as the user running Gleitzeit: only
run workflows you trust ([docs/configuration.md](docs/configuration.md) has
the container mode and the shell allow-list).

## Documentation

All documentation: [docs/README.md](docs/README.md). Examples:
[examples/](examples/README.md). Changes: [CHANGELOG.md](CHANGELOG.md).

## Development

```bash
pip install -e ".[test]"
pytest                               # tests needing Redis or a running server are skipped without them
pytest -m "not api and not redis"    # unit tests only
gleitzeit serve --dev-mode           # auto-reload
```

## License

MIT - see LICENSE.

---

**Version 0.2.0**
