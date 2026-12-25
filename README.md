<img src="https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/docs/images/gleitzeit.svg" alt="Gleitzeit" width="56">

# Gleitzeit

**Auditable workflow execution.**

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25620956.svg)](https://doi.org/10.5281/zenodo.25620956)

Gleitzeit is a distributed workflow execution engine for auditable and
reproducible computation with verifiable execution provenance, supporting both
agentic systems and conventional computational workflows.

Built on **auditability by construction**, Gleitzeit treats execution
provenance as an intrinsic architectural property rather than a supplementary
logging or tracing mechanism.

Dynamically evolving task graphs, content-addressed execution histories,
tamper-evident execution records and selective replay provide a unified
foundation for investigating, reproducing and verifying computational
processes.

Gleitzeit is framework-independent and designed for scientific research,
agentic artificial intelligence, healthcare and other domains requiring
transparent and accountable computation.

**Version** 0.6.0 · **Python** 3.11+, with Redis · **License** [Apache-2.0](LICENSE)

---

## Architectural principles

![Workflow definition (intended computation) → Dynamic task graph (versioned structural evolution) → Distributed execution (inputs, outputs, attempts, files) → Sealed execution record (SHA-256 history, Merkle root) → Selective replay (lineage, run comparison) and Provenance export (W3C PROV, RO-Crate)](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/docs/images/gleitzeit-architecture.svg)

## Auditable execution by design

In Gleitzeit, the execution history is part of every workflow - not an
optional logging or tracing layer.

Every run preserves:

- **Workflow definition** - the original workflow as submitted.
- **Graph evolution** - every structural change during execution, including
  dynamically generated tasks, map expansions, loop iterations and tasks added
  by agents or humans, with attribution and cause.
- **Task execution** - inputs, outputs, files, execution attempts, failures and retries.
- **Run lineage** - relationships between original runs and subsequent replays.

Each run's report also lists what stands out in it - failures, incomplete
items, retries, timeouts, answers that did not fit their schema - found from
the record itself, without a model.

The workflow graph is versioned using a Git-like, append-only commit history.
Commits are content-addressed using SHA-256, making the graph's evolution
independently verifiable. When a run has finished, its records - every task's
input, result, attempts, errors and files - are **sealed** under a Merkle root
bound to that history and anchored in the archive: a later change is detected,
and named.

Tamper-evident does not mean tamper-proof: a change to sealed records is
detected, not prevented. Verification covers the execution provenance and the
integrity of the records, not the correctness of task results, and a task's
internal activity is recorded only as far as the task exposes it
([guarantees and limits](docs/guarantees.md)).

## Replay and reproducibility

A finished workflow can be replayed from any task of its definition onwards,
from any version of its history, or with a modified definition; a single task
can be replayed with the input it had.

Only what receives a different input runs again - one changed prompt runs
that call and what its answer feeds; everything else is reused. The original
run remains unchanged, and the replay creates a new run with explicit lineage
to its predecessor. `gleitzeit diff` compares two runs task by task and names
where they began to differ.
A replay can also require named tasks to be reused: each takes the original's
result or is refused before it runs - so a model call is not repeated by
accident ([required reuse](docs/features/replay.md#required-reuse)).

Completed runs are archived to the filesystem or S3-compatible object storage,
where they remain accessible, inspectable and replayable.

## Standard exports

A run can be exported as **W3C PROV** (PROV-JSON, PROV-N, PROV-JSON-LD,
PROV-O) or as a **Workflow Run RO-Crate** for research repositories -
reconstructed from its records, live or archived. Profiles decide what leaves
the installation: the structure with pseudonyms (default), redacted under your
rules, or everything. [Export](docs/features/export.md)

This makes it possible to reconstruct not only what a workflow produced, but
how it arrived at that result - even when its execution path was determined
dynamically by agents.

**What was intended, what changed, who changed it, and what actually happened
remain traceable.**

## Structured decisions

`gz.model_decision` makes one structured decision from a local or hosted model
as ordinary tasks of the workflow: the model's answer is requested, read,
validated against the caller's JSON Schema and decided in five steps of the
graph - no nested workflow, no wait or scheduler of its own. It works
standalone, in a map body and in a loop.

An offline check (`decisions.check` for an archived or exported run,
`decisions.check_run` for a live one) rebuilds every decision from the run's
own records, with no model call: the request, the model settings actually
given, the visible answer and its readings, the validation, the decision
record and the attempts of all five steps. A legitimate rejection verifies
like an acceptance.

The check establishes the internal consistency of the stored records. It does
not establish what a provider billed, that a request reached the provider
exactly once, or that a wholly replaced, self-consistent set of records is
authentic - that is what seals and the archive are for. It does not bind a
mapped item's decision to the upstream task that produced its prompt or
schema, and a reused answer's source run is verified separately. Gleitzeit
decides nothing about the domain; a schema-valid proposal can still be
rejected by the caller ([structured model decisions](docs/patterns/model_decision.md)).

## Framework-independent orchestration

Gleitzeit does not require a particular agent framework or model provider.

A task can execute:

- A native Gleitzeit agent.
- A Python function, including LangChain, LangGraph or Pydantic AI components.
- A local or remote language model.
- An HTTP request.
- A shell command or external agent, such as Claude Code.

All tasks share the same execution and audit model, regardless of their
implementation. Internal task activity is recorded to the extent that the task
exposes it.

## Installation

```bash
pip install gleitzeit                                     # Python 3.11+

# Redis, if none is running (check: redis-cli ping -> PONG)
brew install redis && brew services start redis          # macOS
sudo apt install redis-server                             # Debian / Ubuntu
docker run -d --name redis -p 127.0.0.1:6379:6379 redis:7-alpine    # anywhere with Docker
```

Redis has no authentication here: the Docker line publishes it on this
machine only (`127.0.0.1`). Keep Redis off other networks
([authentication](docs/authentication.md)).

Docker only (Gleitzeit, Redis and an S3 archive in containers; prints the
URLs and the API token):

```bash
curl -fsSL https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/scripts/install-docker.sh | sh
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
[audit_and_replay.py](examples/audit_and_replay.py). More:
[getting started](docs/getting-started.md),
[examples](examples/README.md).

## Native agentic capabilities

Gleitzeit provides its own building blocks for agentic workflows:

- **Model integration** - Ollama, OpenAI-compatible endpoints and Claude Code
  CLI, with tool calling; a limit per model endpoint, shared by all workers, so
  a local model is not overrun.
- **Dynamic planning** - agents generate subtasks that are executed
  independently by workers.
- **Parallel execution** - fan-out and fan-in with all, any, race and quorum
  join strategies.
- **Reflection loops** - critique and revise with a limit, conditional
  branching, nested maps and loops.
- **Human-in-the-loop** - approval steps within workflow execution.
- **Structured outputs** - server-side JSON extraction, schema validation and
  repair as explicit workflow steps.
- **Structured decisions** - `gz.model_decision`
  ([structured decisions](#structured-decisions)).
- **Files** - what tasks produce (papers, images, reports) is kept with the run
  by its SHA-256; later tasks read it, models look at images, HTTP tasks upload
  it - and the run shows which task read which file.
- **Research sources** - PubMed, OpenAlex, arXiv and Crossref as task types, an
  academic search across them, publications looked up and verified; each
  source's rate limit shared by all workers.

These capabilities operate within the same versioned, auditable execution model.

For example - per question a draft and two rounds of improvement, all
questions in parallel:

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

## Web UI

`gleitzeit serve` also starts a web UI (http://localhost:8004) that shows
what each run recorded:

- **Results** - the latest results at a glance, as text or an expandable JSON tree;
- **Workflows** - every run with its result, tasks, timeline, the model calls
  of its agents, its history (each graph version and why it was made, and
  whether its records still match their seal), its definition, report and
  logs; compare it with another run, replay it, download it as PROV or an
  RO-Crate;
- **Tasks** - each task's input, result and attempts (a model's invalid
  answers included), its events and logs; replay a single task;
- **Agents** - the model calls across runs: who was asked what, in which
  round, with what answer;
- **Files** - every run's files, shown in place (images, PDFs, text, JSON),
  with the task that wrote and the tasks that read each one;
- **System** - workers, storage (Redis and the archive) and logs.

The latest results, one opened as a JSON tree - a research run's PubMed papers:

![The results page of the web UI: the latest runs, a research run's result opened as an expandable JSON tree](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/docs/images/ui-results.png)

A run's history - each version of its graph, why it was made, its hash (a
literature search agent, each search round a new version):

![A run's history in the web UI: each graph version with its cause, tasks, time and commit hash, verified](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/docs/images/ui-history.png)

The model calls of its agents, round by round - a supervisor delegating to
specialist agents:

![The agents of a run in the web UI: a supervisor's agent loop, each round with the specialist it asked and the answer](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/docs/images/ui-agents.png)

The files of a run - the papers' full texts, stored by their SHA-256, with
the task that wrote and the task that read each one:

![The files of a research run in the web UI: full texts as JSON and XML, the task that wrote and the task that read each, type and size](https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.6.0/docs/images/ui-files.png)

## Scientific and reference applications

<img src="https://raw.githubusercontent.com/leifmarkthaler/planspiel/v0.5.4/docs/images/planspiel.svg" alt="Planspiel" width="48">

[Planspiel](https://github.com/leifmarkthaler/planspiel) is a reproducible world simulation framework built on Gleitzeit for evaluating dynamic environments, interventions and decision-making strategies. It uses Gleitzeit for experiment execution, counterfactual branching, replay and verifiable provenance.

## Documentation

| | |
|---|---|
| Workflow definitions, references, statuses, JSON answers | [docs/workflows.md](docs/workflows.md) |
| Workflows in Python | [docs/PYTHON_API.md](docs/PYTHON_API.md) |
| Patterns: join rules, map, loops, branching, planner, agent loop, model decisions | [docs/patterns/](docs/README.md) |
| Task types: `python`, `shell`, `http`, `ollama`, `openai`, `vllm`, `validation`, `json`, `kev`, `pubmed`, `openalex`, `arxiv`, `crossref`, `academic` | [docs/handlers/](docs/README.md#handlers) |
| Run history, replay, diff, the evidence seal, exports (PROV, RO-Crate), files, archive, signals, timers, retries, events | [docs/features/](docs/README.md) |
| What is guaranteed and what not | [docs/guarantees.md](docs/guarantees.md) |
| Command line | [docs/cli.md](docs/cli.md) |
| Everything | [docs/README.md](docs/README.md) · [CHANGELOG.md](CHANGELOG.md) · [ROADMAP.md](ROADMAP.md) |

## Security and guarantees

One API token protects the API and the UI ([authentication](docs/authentication.md)).
Both speak plain HTTP and listen on all network interfaces by default: bind
them to `127.0.0.1`, or put a TLS proxy in front before other machines reach
them, and keep Redis private. Python and shell tasks run as the user
running Gleitzeit: only run workflows you trust (container mode and a shell
allow-list: [configuration](docs/configuration.md)).

What the run records guarantee and what they do not:
[guarantees and limits](docs/guarantees.md).

## Citation

If you use Gleitzeit in your research, please cite this software; the
citation metadata are in [CITATION.cff](CITATION.cff).

Cite the concept DOI
[10.5281/zenodo.25620956](https://doi.org/10.5281/zenodo.25620956) for
Gleitzeit in general, and the version DOI
[10.5281/zenodo.25620957](https://doi.org/10.5281/zenodo.25620957) for the
exact version used, Gleitzeit 0.6.0.

## Development

```bash
pip install -e ".[test]"
pytest                               # 8 processes; tests needing Redis or a running server are skipped without them
pytest -n 0                          # one process (pdb, -s)
```

The suite's runs (label `test`) are deleted from Redis when it ends
(`--keep-test-runs` keeps them); `python scripts/clean_test_runs.py` deletes
all of them.

## Third-party software

The web UI bundles [htmx](https://htmx.org) 1.9.10
(`src/gleitzeit/ui/static/vendor/htmx-1.9.10.min.js`; source:
[bigskysoftware/htmx](https://github.com/bigskysoftware/htmx/tree/v1.9.10)),
copyright (c) 2020, Big Sky Software, under the BSD 2-Clause licence. Its
licence text ships next to it:
[`htmx-1.9.10.LICENSE.txt`](src/gleitzeit/ui/static/vendor/htmx-1.9.10.LICENSE.txt).

## License

[Apache-2.0](LICENSE). Releases up to 0.5.9 remain available under the MIT
licence they were published with.
