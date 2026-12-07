# Gleitzeit

**Auditable agentic orchestration.**

Gleitzeit is a lightweight, distributed orchestration engine for agentic
systems and conventional workflows. Its central principle is **auditability
by construction**: a run does not just get logged - it produces a persistent,
verifiable and replayable record of what happened.

Designed with scientific research, healthcare and other regulated AI
applications in mind - for anyone who values control, simplicity and
transparency. 

**Version** 0.4.1 · **Python** 3.11+, with Redis · **License** [PolyForm Noncommercial 1.0.0](LICENSE) - free for personal use and public research

---

## What a run records

- the workflow as submitted, and how its graph changed while it ran - every
  map item, loop iteration and task added by an agent or a person, with who
  added it and why;
- each task's input, result and attempts, failures and retries included;
- how a run relates to its replays.

The graph's history is git-like: append-only commits, content-addressed with
SHA-256 and verifiable. A finished run can be **replayed** from any task, with
changed parameters or a changed definition - unaffected results are reused,
the original stays as it was, the replay is a new run linked to it. Finished
runs move to the filesystem or S3-compatible storage and stay readable and
replayable there.

So two questions stay answerable after the run: *what was supposed to happen,
and what actually happened?*

## Not tied to one framework

A task can be a Gleitzeit agent step, a Python function (using LangChain,
LangGraph, Pydantic AI or anything else), a call to a local or remote model,
an HTTP request or a shell command - the Claude Code CLI, say. Gleitzeit
records each task's input, result and attempts; what happens *inside* a task
is recorded as far as the task reports it.

Gleitzeit also brings its own agentic building blocks:

- models through Ollama, any OpenAI-compatible service or the Claude Code CLI, with tool calling;
- agent loops and planning - an agent decides the subtasks, a worker runs each;
- parallel agents with join rules: all, any, the first (a race), N of them (a quorum);
- reflection loops with a limit, branching, approval by a person; maps and loops nest;
- model answers as checked data - JSON found and checked on the server,
  repaired or validated against a schema as steps of their own.

```python
import gleitzeit as gz

def ask(prompt, name):
    return gz.ollama(prompt, "qwen3.5:4b", think=False, name=name)

def improve(previous):
    return ask(f"Make this answer clearer: {previous.response}", name="improve")

def answer(question):
    draft = ask(f"Answer in two sentences: {question}", name="draft")
    return gz.loop(improve, start=draft, max_iterations=2, name="polish")

@gz.workflow
def answers(questions):
    return gz.map(answer, questions)        # all questions in parallel

run = answers.run(["What is a message queue?", "Why hash a history?"])
print([r.response for r in run.result])
```

## Install

```bash
pip install gleitzeit                                     # Python 3.11+

# Redis, if none is running (check: redis-cli ping -> PONG)
brew install redis && brew services start redis          # macOS
sudo apt install redis-server                             # Debian / Ubuntu
docker run -d --name redis -p 6379:6379 redis:7-alpine    # anywhere with Docker
```

Docker only (Gleitzeit, Redis and an S3 archive in containers; prints the
URLs and the API token):

```bash
curl -fsSL https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.4.1/scripts/install-docker.sh | sh
```

## Quick start

```bash
gleitzeit serve                  # API on :8000, web UI on :8004, all workers
```

A workflow in YAML - `hello.yaml`:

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
gleitzeit submit --show-result hello.yaml        # 45
```

The same in Python - functions become tasks, passing a result makes a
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

With a language model - one call per city, in parallel, each answer as
checked JSON (the server asks again, up to twice, if an answer has none):

```python
def fun_fact(city):
    return gz.ollama(f'One fun fact about {city}. Answer as JSON: {{"fact": "..."}}',
                     "qwen3.5:4b", think=False, extract="json", invalid_json={"retry": 2},
                     name="fun_fact")

@gz.workflow
def facts(cities):
    return gz.map(fun_fact, cities)

for fact in facts.run(["Berlin", "Paris", "Rome"]).result:
    print(fact.json["fact"])
```

Every run is in the web UI (http://localhost:8004; the token:
`gleitzeit token`) and on the command line (`gleitzeit workflow list`,
`gleitzeit workflow status <run>`). Replaying a run with one prompt changed:
[11_audit_and_replay.py](examples/agentic/11_audit_and_replay.py). More:
[getting started](docs/getting-started.md),
[agentic examples](examples/agentic/README.md).

## The web UI

`gleitzeit serve` also starts a web UI (http://localhost:8004) that shows
what each run recorded:

- **Results** - the latest results at a glance, as text or an expandable JSON tree;
- **Workflows** - every run with its result, tasks, timeline, the model calls
  of its agents, its history (each graph version and why it was made), its
  definition, report and logs; replay a run from here;
- **Tasks** - each task's input, result and attempts (a model's invalid
  answers included), its events and logs; replay a single task;
- **Agents** - the model calls across runs: who was asked what, in which
  round, with what answer;
- **System** - workers, storage (Redis and the archive) and logs.

The latest results, one opened as a JSON tree:

![The results page of the web UI: the latest runs, one result opened as an expandable JSON tree](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/0.4.1/docs/images/ui-results.png)

A run's history - each version of its graph, why it was made, its hash:

![A run's history in the web UI: each graph version with its cause, tasks, time and commit hash, verified](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/0.4.1/docs/images/ui-history.png)

The model calls of its agents, round by round:

![The model calls of a run's agents in the web UI: two agent loops, each round with its step and answer](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/0.4.1/docs/images/ui-agents.png)

## Documentation

| | |
|---|---|
| Workflow definitions, references, statuses, JSON answers | [docs/workflows.md](docs/workflows.md) |
| Workflows in Python | [docs/PYTHON_API.md](docs/PYTHON_API.md) |
| Patterns: join rules, map, loops, branching, planner, agent loop | [docs/patterns/](docs/README.md) |
| Task types: `python`, `shell`, `http`, `ollama`, `openai`, `vllm`, `validation`, `json` | [docs/handlers/](docs/README.md#handlers) |
| Run history, replay, archive, signals, timers, retries, events | [docs/features/](docs/README.md) |
| Command line | [docs/cli.md](docs/cli.md) |
| Everything | [docs/README.md](docs/README.md) · [CHANGELOG.md](CHANGELOG.md) |

## Security

One API token protects the API and the UI ([authentication](docs/authentication.md)).
Both speak plain HTTP - put a TLS proxy in front before exposing them beyond
localhost, and keep Redis private. Python and shell tasks run as the user
running Gleitzeit: only run workflows you trust (container mode and a shell
allow-list: [configuration](docs/configuration.md)).

## Development

```bash
pip install -e ".[test]"
pytest                               # 8 processes; tests needing Redis or a running server are skipped without them
pytest -n 0                          # one process (pdb, -s)
gleitzeit serve --dev-mode           # auto-reload
```

The suite's runs (label `test`) are deleted from Redis when it ends
(`--keep-test-runs` keeps them); `python scripts/clean_test_runs.py` deletes
all of them.

## License

[PolyForm Noncommercial 1.0.0](LICENSE) - free for personal use and public research.
