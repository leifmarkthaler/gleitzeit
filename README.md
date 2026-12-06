# Gleitzeit

**Auditable agentic orchestration.**

Gleitzeit is a lightweight, distributed orchestration engine for building
transparent, reproducible and accountable agentic systems and conventional
workflows. It is designed with scientific research, healthcare and other
regulated AI applications in mind - but anyone who values control, simplicity
and transparency should enjoy using it.

Built on Redis, with a git-like run graph for replay and audit, and
S3-compatible storage for persistence.

**Version:** 0.3.2
**Python:** 3.11+
**License:** [PolyForm Noncommercial 1.0.0](LICENSE) - free for personal use,
research and noncommercial organisations; commercial use on request (see
[License](#license))

---

## What it does

You describe a workflow - its tasks and what they depend on - in YAML or as
Python functions. Gleitzeit runs it on its workers and keeps a complete record
of the run.

**Build** conventional pipelines and agentic systems from the same parts:

- tasks that run Python, shell commands, HTTP requests, checks, timers - and
  language models, local (Ollama) or any OpenAI-compatible service;
- parallel by default, with join rules: wait for all, for any, for the first
  (a race) or for N of them (a quorum);
- map (one task, or a chain of tasks, per item), loops with a limit
  (critique and revise), branching, approval by a person, and agent loops in
  which the model calls tools - all of them nest.

**Run** them reliably: workers keep no state of their own, so more workers -
also on more machines - mean more throughput; temporary errors are retried, the
work of a crashed worker is picked up, model servers sit behind circuit
breakers.

**Audit** every run: its graph is a git-like, hash-chained history - each task
with its input, output and attempts, and for every map item, loop iteration or
task added at run time the reason it exists. Verify it, resume a failed run,
replay any run from any task; finished runs go to S3-compatible storage.

An agentic workflow - per question a draft from a local model, then two rounds
of improvement, all questions in parallel:

```python
import gleitzeit as gz

def ask(prompt, name):
    return gz.ollama(prompt, "qwen3.5:4b", think=False, name=name)

def improve(previous):
    return ask("Make this answer clearer. Answer with the improved answer only: "
               f"{previous.response}", name="improve")

def answer(question):
    draft = ask(f"Answer in two sentences: {question}", name="draft")
    return gz.loop(improve, start=draft, max_iterations=2, name="polish")

@gz.workflow
def answers(questions):
    return gz.map(answer, questions)

run = answers.run(["What is a message queue?", "Why hash a history?"])
print([r.response for r in run.result])
```

All of it - tasks, map, loops, join rules, branching, agents, reading a run's
history - in Python: [Workflows in Python](docs/PYTHON_API.md).

## Install

With pip (Python 3.11+) and a Redis:

```bash
pip install gleitzeit

# Redis, if none is running (check: redis-cli ping -> PONG)
brew install redis && brew services start redis          # macOS
sudo apt install redis-server                             # Debian / Ubuntu (starts it)
docker run -d --name redis -p 6379:6379 redis:7-alpine    # anywhere with Docker
```

With Docker only (no Python needed) - Gleitzeit, Redis and RustFS (the
archive) in containers, started and checked; it prints the URLs and the API
token:

```bash
curl -fsSL https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.3.2/scripts/install-docker.sh | sh
```

With the package installed, `gleitzeit docker init --up` writes the same setup
into `./gleitzeit-docker` and starts it. From source: `pip install -e .` (or
`uv sync`).

## Quick start

**1. Start Gleitzeit** (installed as above, with a Redis running):

```bash
gleitzeit serve                  # API on :8000, web UI on :8004, all workers
```

**2. A workflow in YAML** - `hello.yaml`:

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
gleitzeit submit --show-result hello.yaml        # runs it, prints the result: 45
```

**3. The same in Python** - functions become tasks, passing a result makes a
dependency:

```python
import gleitzeit as gz

@gz.task
def numbers():
    return list(range(10))

@gz.task
def total(values):
    return sum(values)

@gz.workflow
def hello():
    return total(numbers())

print(hello.run().result)        # 45
```

How this works, and everything else you can write in Python:
[Workflows in Python](docs/PYTHON_API.md).

**4. With a language model** - one call per city, in parallel (needs
[Ollama](https://ollama.com) and `ollama pull qwen3.5:4b`):

```python
def fun_fact(city):
    return gz.ollama(f"One fun fact about {city}, in one sentence.", "qwen3.5:4b",
                     think=False, name="fun_fact")

@gz.workflow
def facts(cities):
    return gz.map(fun_fact, cities)

for fact in facts.run(["Berlin", "Paris", "Rome"]).result:
    print(fact.response)
```

Give each step a name (`name=`): the names are what the run's history, the
UI and `run.tasks` show - `fun_fact[0]`, `fun_fact[1]`, ... - which matters
most for agents with several steps.

With [Claude Code](https://docs.anthropic.com/en/docs/claude-code) instead
(installed and logged in) - a `claude -p` call is a shell task:

```python
def fun_fact(city):
    return gz.shell("claude", "-p", f"One fun fact about {city}, in one sentence.",
                    "--model", "haiku", "--tools", "", timeout=180, name="fun_fact")

@gz.workflow
def facts(cities):
    return gz.map(fun_fact, cities)

for fact in facts.run(["Berlin", "Paris", "Rome"]).result:
    print(fact.stdout)
```

**5. See what was recorded** - every run is in the web UI
(http://localhost:8004, log in with the token `gleitzeit token` prints), and
on the command line:

```bash
gleitzeit workflow list                          # recent runs
gleitzeit workflow status <run id>               # one run, task by task
curl -H "X-API-Key: $(gleitzeit token)" \
     "http://localhost:8000/workflows/<run id>/history?verify=true"
```

The history shows each version of the run's graph and why it was made - for
`facts`: the submitted workflow, then the map adding `fun_fact[0]`,
`fun_fact[1]`, `fun_fact[2]` - each with its content hash, and
`"verified": true`.

Change one prompt and replay the run: only that step runs again, the rest is
reused, and the new run is linked to the old one -
[11_audit_and_replay.py](examples/agentic/11_audit_and_replay.py) shows it
end to end and compares both runs.

More: [docs/getting-started.md](docs/getting-started.md); the agentic patterns
with Claude, with a local model or with Gemma 4:
[examples/agentic/](examples/agentic/README.md).

## Features

| | |
|---|---|
| Workflow definitions: fields, `${task.field}` references, statuses | [docs/workflows.md](docs/workflows.md) |
| Workflows in Python: `gz.map`, `gz.loop`, `gz.first`, `gz.quorum`, `gz.approval`, `gz.when`, `gz.agent`, auditing a run | [docs/PYTHON_API.md](docs/PYTHON_API.md) |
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
| Task types: `python`, `shell`, `http`, `ollama`, `openai` (any OpenAI-compatible service), `vllm`, `validation` | [docs/handlers/](docs/README.md#handlers) |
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

From 0.4.0, Gleitzeit is licensed under the
[PolyForm Noncommercial License 1.0.0](LICENSE) - source-available, free for
noncommercial use. Versions up to 0.3.2 remain under the MIT license they were
released with.

| Use | |
|---|---|
| Personal - research, experiments, study, hobby projects, without an anticipated commercial application | free |
| Universities and schools, public research organisations, charities, public safety and health organisations, environmental organisations, government institutions | free |
| Commercial use - in or for a company, also internally and for evaluation | needs a commercial license |

**Commercial licenses** are available on request: open a
[commercial license request](https://github.com/leifmarkthaler/gleitzeit/issues/new?template=commercial-license.md)
on GitHub. Whether an organisation counts as noncommercial (a hospital, for
instance, depends on who runs it) - ask the same way if in doubt.

---

**Version 0.3.2**
