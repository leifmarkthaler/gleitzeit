# Workflows in Python

Write a workflow as Python functions: tasks are functions, passing one
task's result to another makes a dependency. It becomes the same definition
as a YAML file ([workflows.md](workflows.md)) and runs the same way - on the
workers, with retries, in the UI, recorded, archived, replayable.

```python
import gleitzeit as gz
```

For the complete API (submit any definition, status, events, cancel, replay,
lineage, metrics) there is [GleitzeitClient](CLIENT_GUIDE.md).

## A first workflow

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
    return total(numbers())       # numbers' result goes into total

run = hello.run()                 # submit, wait, collect
print(run.result)                 # 45 - the result of what the workflow returned
print(run["numbers"])             # [0, 1, ..., 9] - any task's result by name
```

### How it works

`hello.run()` calls the workflow function **once, locally**, only to record
which tasks exist. Calling a task there does not run it - it returns a
**reference** to its future result (`${numbers}`). Passing a reference to
another task, or putting it into a string, makes that task depend on it. The
recorded graph is an ordinary workflow definition:

```python
hello.to_dict()     # {"name": "hello", "tasks": [{"name": "numbers", ...}, {"name": "total", ...}]}
hello.to_yaml()     # the same as YAML - `gleitzeit submit` runs it
```

The workflow's name is the function's name and its docstring the
description; `@gz.workflow(name="nightly-report", description="...")` sets
them. A workflow function may take arguments: `report.run(3)` passes them on.

### The one rule

Inside a workflow function results are references, not values - nothing has
run yet. So `if total(data) > 10:` or `for row in load():` cannot work (you
get a `DefinitionError` saying so). Decide inside a task, with
[`gz.when`](#combinators), or let a [map](#map) go over the items. Plain Python
values are fine - loops over the workflow's arguments build tasks:

```python
@gz.workflow
def word_counts(texts):
    for i, text in enumerate(texts):
        word_count(text, name=f"count_{i}")
```

## Tasks

### `@gz.task` - a Python function

```python
@gz.task(timeout=120, retry=2, env={"MODE": "fast"})
def total(data, factor=1):
    return sum(data["rows"]) * factor
```

The function's source code is sent and runs on a worker as a Python task; its
return value (JSON) is the result. It gets **its arguments, builtins and the
modules imported at the top of your file** (sent as `import` lines) - not other
variables, functions or classes of your script. Using one is refused when the
task is defined, with the name. Import other things inside the function.

Only the source is sent, not your environment: **packages the function
imports must be installed where the workers run** - in the Python that runs
`gleitzeit serve` (or in the container image, with container mode).

```python
@gz.task
def word_count(url):
    import requests                      # installed next to gleitzeit: pip install requests
    return len(requests.get(url, timeout=30).text.split())
```

Not installed there, the task fails with `ModuleNotFoundError` - a code
error, not retried. With several machines, install the same packages on each.

Arguments are JSON values or references. `total.fn(...)` calls the plain
function - for tests, no Gleitzeit needed.

Files: what the function writes into `output_dir` is kept as a file of the
run; `files=` gives it files of tasks before it - `summarize(files=[paper])`
(all of that task's files) or `paper["*.pdf"]` - at `input_files` (paths) in
`input_dir`. `gz.shell(..., files=...)` too; `gz.ollama(..., images=[page])`
and `gz.openai(..., images=...)` show images of the run to a model;
`gz.http(..., save_as="page.html")` keeps an answer as a file,
`body_file=` sends one, `files=` uploads them (multipart, `file_field=`,
`data=`). See [files](features/files.md).

A task's name is its function name (`count`, `count_2`, ... when used several
times); pass `name=` to choose: `total(data, name="sum_a")`, or set a default
with `@gz.task(name=...)`. Two tasks with the same explicit name are a
`DefinitionError`.

### Other task types

| | Task type | Result |
|---|---|---|
| `gz.shell(command, *args, stdin=, env=, cwd=, parse=, ok_exit_codes=, extract=, invalid_json=)` | a command-line program ([shell](handlers/shell.md)) | `.stdout`, `.stderr`, `.exit_code` |
| `gz.http(url, method="get", headers=, json=, save_as=, body_file=, files=, ...)` | an HTTP request ([http](handlers/http.md)) | the response (with `save_as`: `.file`, `.size`, ...) |
| `gz.ollama(prompt, model, think=, format=, tools=, ...)` | a local model through Ollama ([ollama](handlers/ollama.md)); with `tools` the chat API with tool calling | `.response`; with tools also `.message` (`.tool_calls`) |
| `gz.embed(texts, model)` | embeddings of a text or a list of texts, one call to Ollama ([ollama](handlers/ollama.md)) | `.embeddings` (a vector per text, in order), `.dimensions`, `.model_digest` (the model's exact version) |
| `gz.openai(prompt, model, endpoint=, tools=, system=, ...)` | an OpenAI-compatible service: Gemini / Gemma 4, OpenAI, vLLM, ... ([openai](handlers/openai.md)) | `.response`, `.message` (`.tool_calls`) |
| `gz.repair_json(text)` | almost-valid JSON repaired, as a step of its own ([json](handlers/json.md)): trailing commas, single quotes, comments, `True` / `None`, ... | `.json`, `.repaired`, `.changes` |
| `gz.validate_json(data, schema, on_invalid=)` | data checked against a JSON Schema or a pydantic class's schema ([json](handlers/json.md)); the schema may also be a task's result, e.g. loaded from a file: `gz.repair_json(gz.custom("file", method="file/load", path=...).content).json` (since 0.5.9) | `.valid`, `.json`, `.errors` |
| `gz.model_decision(model, prompt, schema, options=, reader=)` | one structured decision from `ollama:<model>` or `openai:<endpoint>/<model>`: the request checked before inference, the existing model call, the whole answer read (`strict-v1`, `compat-v0` recorded), validated against the schema, offline-verifiable ([model_decision](patterns/model_decision.md)) | `.status`, `.proposal`, `.rejection`, `.readings`, `.validation`, `.completion`, `.hashes` |
| `gz.python(code, env=, **inputs)` | Python code as text ([python](handlers/python.md)); keyword arguments arrive in `inputs` | `result` |
| `gz.kev.decide(state, questions, separate=)`, `.permute(state, questions, question, n_perm=)`, `.models()` | Kev, a decision model: typed questions about a text ([kev](handlers/kev.md)) | `.answers` (per question: `choice` / `noul` / `score`, `probabilities`), `.response`, `.model` |
| `gz.pubmed.search(query, ...)`, `.summary(pmids)`, `.abstract(pmids)`, `.fulltext(pmcid)` | PubMed and PMC ([pubmed](handlers/pubmed.md)); `fulltext` keeps the article as files of the run | `{query, total, results}`, ... |
| `gz.openalex.search(query)` / `.work(doi=...)`, `gz.arxiv.search(query)` / `.paper(id)` / `.pdf(id)`, `gz.crossref.search(query)` / `.work(doi)` | scholarly sources in one record format ([academic](handlers/academic.md)); `arxiv.pdf` keeps the PDF as a file of the run | `{query, total, results}`, a record |
| `gz.academic.search(query, sources=)`, `gz.academic.lookup(doi=, title=)` | one search across the sources, merged; a publication looked up and checked ([academic](handlers/academic.md)) | `.candidates`; `.verified`, `.reason`, `.record` |
| `gz.custom(type, method=, **params)` | any task type, e.g. `gz.custom("timer", method="timer/sleep", duration=5)` | |

All of them, and task functions, accept `name=`, `depends_on=[...]` (order
without passing data) and `join=`, `optional=`, `cancel_remaining=`
([join rules](patterns/join_rules.md)). The task types (but `repair_json`
and `validate_json`) also take `timeout=`
(seconds, 1-3600; default: the handler's configured default, else 300 -
above 3600 is a `DefinitionError` naming the limit, since 0.5.9) and
`retry=` (the number of retries of transient errors) - for task functions
these go on the decorator.

Model tasks and `gz.shell` take `extract="json"`: the server finds the JSON in
the answer and adds it as `.json`; `invalid_json="fail"` (default) or
`invalid_json={"retry": 2}` when there is none
([JSON answers](workflows.md#json-answers)):

```python
verdict = gz.ollama(f"Review {draft}. Answer as JSON with approved and fixes.",
                    model="qwen3.5:4b", extract="json", invalid_json={"retry": 2})
fix(draft, verdict.json.fixes)
```

A model call you use often is best a helper of your own - it only adds a task,
so it reads like a task type:

```python
def ask(prompt):
    return gz.ollama(prompt, "qwen3.5:4b", think=False, timeout=180, retry=2)
```

**Claude Code** is a shell task: `claude -p` answers and exits. `--tools`
decides what it may do - `""` nothing but answer, `"Read,Grep,Glob"` read the
files in `cwd`, more tools to change them:

```python
def claude_code(prompt, cwd=None, tools=""):
    return gz.shell("claude", "-p", prompt, "--model", "haiku", "--tools", tools,
                    cwd=cwd, timeout=300, retry=2)          # result: .stdout

@gz.workflow
def review(project):
    return claude_code("Review app.py for bugs. At most 3 findings.", cwd=project, tools="Read,Grep,Glob")

print(review.run("/path/to/project").result.stdout)
```

[examples/claude_code_review.py](../examples/claude_code_review.py)
reviews files in parallel this way - one Claude Code session per file - and
summarises the findings.

### References

| In the workflow function | Becomes | Means |
|---|---|---|
| `r = total(...)`, then `r` | `${total}` | the whole result |
| `r.stdout`, `r["rows"]` | `${say.stdout}`, `${load.rows}` | a field |
| `r[0]`, `r["rows"][-1]` | `${pick.0}`, `${load.rows.-1}` | an element of a list |
| `f"total: {r}"` | `"total: ${total}"` | inserted into text |

A reference that is a whole argument keeps the value's type (a dict stays a
dict); inside text it is inserted as text (JSON for non-strings). If the field
does not exist when the task runs (`${load.rowz}`), that task fails with
`[TASK_PARAMETER_ERROR]` naming the fields there are - it does not run with
the `${...}` text.

`${...}` you write yourself in a string is a reference only if it names a task
of the workflow; otherwise it stays text - an f-string like `f"${price}"` in
Python code stays Python, `${HOME}` in a shell script stays a shell variable.
`$${...}` is always the literal text `${...}`. `${workflow.id}` and
`${workflow.name}` are filled in at run time, as in YAML.

## Patterns

The same patterns as in YAML ([map](patterns/map.md), [loops](patterns/loop.md),
[join rules](patterns/join_rules.md), [branching](patterns/branching.md),
[planner](patterns/planner.md), [agent loop](patterns/agent.md)), as functions.
They nest, up to 3 levels ([larger systems](patterns/map.md#larger-systems)).

```python
@gz.workflow
def research(topic):
    questions = decompose(topic)
    findings = gz.map(investigate, questions)           # one task per question, results in order
    report = synthesize(findings)
    return gz.loop(review, start=report,                # review(report), review(...) ...
                   until="approved == True",           # a field of review's result
                   max_iterations=3)
```

### Map

`gz.map(fn, items)` runs `fn` once per element of `items` - a task's result, a
field of it, or a list - in parallel; its result is the list of the elements'
results, in order.

- `fn` is a `@gz.task` (the element goes to its first parameter not given -
  `gz.map(total, rows, factor=2)`) or any function adding tasks for one
  element and returning its last: one task
  (`lambda doc: ask(f"Summarise {doc}")`), several, or a `gz.loop` / `gz.map`.
- Each element's tasks are named with the position: `investigate[0]`,
  `investigate[1]`, ...; the map's own name holds the list. Tasks inside a
  map are not visible outside it - use the map's result.
- A lambda is fine for one quick call. For agents - several steps per
  element - write a named function and give each step a `name=`: the names
  are what the history, the UI and `run.tasks` show (`draft[0]`, `check[0]`
  rather than `ollama[0]`, `ollama[1]`).
- `gz.item` is the element (a placeholder, filled in per element),
  `gz.item_index` its position. In a map nested inside `fn` they are the inner
  map's; to use the outer element there, make it a task's result first.
- `max_items=` (default 100, up to 1000) - a longer list fails the map task;
  `join=` / `cancel_remaining=` apply to the elements: with
  `join="all_done"` a failure stays in its element (`None` in the list).

```python
def answer(question):                                   # several tasks per element
    return write_up(notes_on(question))                 # the element's result: its last task
answers = gz.map(answer, questions, join="all_done")
```

### Loops

`gz.loop(body, start=, until=, max_iterations=, on_limit=)` repeats `body`
until `until` holds, at most `max_iterations` times; its result is the last
iteration's.

- `body(previous)` adds one iteration's tasks and returns the last one;
  `previous` is the previous iteration's result (in the first: `start`),
  `gz.iteration` its number. A `@gz.task` works as a body too.
- `until` is an expression over the iteration's result fields
  (`"approved == True"`) or its tasks by name
  (`"critique.approved == True"`). Without it the loop runs
  `max_iterations` times.
- Iterations are named `critique#1`, `critique#2`, ...; in a map
  `revise[0]#2` (iteration 2 for element 0).

```python
def improve(previous):
    notes = critique(previous)
    return revise(previous, notes)          # the iteration's result

final = gz.loop(improve, start=draft(), until="critique.approved == True", max_iterations=3)
```

### Join rules

When a task may run, given how its dependencies ended - `join="all_done"`
(after all, however they ended), `"any_succeeded"`, `"first_succeeded"`,
`{"min_succeeded": 2}`; `optional=True` (its failure does not fail the run);
`cancel_remaining=True` (stop the others once the join is met). With a rule
that lets a task run without all of its dependencies, an argument that is
another task's result is `None` if that task did not complete. See
[join rules](patterns/join_rules.md).

### Combinators

Common multi-agent patterns as functions - each returns a result you pass on
like any other, and each is built from the pieces above (map, join rules,
validation, signals, loops), so YAML can do the same:

```python
answer   = gz.first(ask, ["first prompt", "second prompt"])   # a race: the first answer, the others stop
verdicts = gz.quorum(2, judge, [draft, draft, draft])         # the first 2 of 3 judgements (not a vote)
results  = gz.all(a(), b(), c(), tolerate=True)               # all of them; a failed one is None
decision = gz.approval("publish-post", after=draft)           # waits for: gleitzeit signal send <run> publish-post
reply    = gz.when("category == 'bug'", ticket,               # decided at run time
                   then=file_bug, otherwise=answer_it)
```

| | result | built from |
|---|---|---|
| `gz.first(fn, items)` / `gz.first(*results)` | the first result that completes; the others are stopped | map or tasks + `first_succeeded` + `cancel_remaining` |
| `gz.quorum(n, fn, items)` / `gz.quorum(n, *results)` | the first `n` results that succeed (a list); the others are stopped (`cancel_remaining=False` lets them finish). A quorum, not a vote: the `n` answers may disagree - for a vote, collect all answers and count them ([quorum, consensus, voting](patterns/join_rules.md#quorum-consensus-voting)) | `{min_succeeded: n}` |
| `gz.all(*results, tolerate=False)` | the results as a list, in order; with `tolerate=True` a failed one is `None` and the run continues (`completed_with_failures`) | `all_done` |
| `gz.approval(signal, after=, timeout=86400)` | the signal's payload; the run is `waiting` until it arrives (`gleitzeit signal send`, `client.send_signal`). `timeout` is the wait's own (seconds; may be days) - not a task's `timeout=`, which is at most 3600 s: `gz.custom("signal", method="signal/wait", timeout=...)` sets the task's limit and is refused above 3600 s | `signal/wait` |
| `gz.when(condition, value, then=, otherwise=)` | the result of the branch that ran; the condition is over the value's fields (`"score > 0.8"`) or `value` itself; without `otherwise` it is skipped when false | validation tasks (skip) + `any_succeeded` |

`then` / `otherwise` are a `@gz.task` (called with the value) or a function
that adds tasks and returns the branch's result.

**These combinators add a `python` task.** `gz.when`, `gz.first`,
`gz.quorum` and `gz.all` collect their result in a small internal `python`
task (named after the combinator, e.g. `when`, or after `name=`): it picks the
branch that ran, or lists the results. So a workflow built with them contains
Python code, though you wrote none - which matters where a workflow should
contain no code (a review, a policy). Removing that task is planned for a
later release. Built without code, a branch is two validation tasks with
`on_failure="skip"` and the branches after them; the tasks that use the
outcome take the branch results directly, with a tolerant join (one branch is
skipped) - the same as the YAML in [branching](patterns/branching.md):

```python
order = gz.custom("http", method="http/get", url=..., name="order")
large = gz.custom("validation", method="validation/evaluate", name="is_large",
                  conditions=["total >= 100"], context=order, on_failure="skip")
small = gz.custom("validation", method="validation/evaluate", name="is_small",
                  conditions=["total < 100"], context=order, on_failure="skip")
express = ship_express(order, depends_on=[large])      # skipped unless is_large holds
standard = ship_standard(order, depends_on=[small])    # skipped unless is_small holds
# a consumer of either: depends on both, join="any_succeeded"
```

### Agents

`gz.agent(decide, tools=[...], question=, max_rounds=)` is an agent loop: each
round `decide(state)` asks a model what to do, the chosen tool runs as its own
task, and its result goes into the next round - until the model answers. Tools
are task functions, described to the model by their name and docstring
(`gz.tool_specs(tools)` makes the definitions). With a model that supports
tool calling, pass the tools to it:

```python
@gz.task
def lookup(name):
    """A fact from the knowledge base, e.g. "mount everest height"."""
    ...

def decide(state):
    return gz.ollama(f"Answer the question in the state, using the tools.\n\n{state}",
                     "qwen3.5:4b", tools=[lookup], think=False)

@gz.workflow
def facts(question):
    return gz.agent(decide, tools=[lookup], question=question, max_rounds=6)

print(facts.run("How high is Mount Everest?").result["answer"])
```

The result is the last state: `answer`, `done`, and `steps` - every tool call
with its input and result. See [agent loop](patterns/agent.md).

## Running and results

```python
run = report.run(api_url="http://server:8000", api_key="...", timeout=600)
run = await report.run_async()            # in async code
workflow_id = report.submit()             # don't wait (submit_async in async code)

run.status                                # "completed", "completed_with_skips", "failed", ... ("timeout")
run.ok                                    # finished without failure (completed, also with skips)
run.result                                # the result of what the workflow function returned (its `result:`)
run.report                                # the run's report: result, outcome, tasks, history (features/reports.md)
run.report_markdown()                     # the same as Markdown (await run.report_async(format=...) in async code)
run["say"]                                # a task's result; TaskFailed if that task did not complete
run.results                               # {task name: result} of the completed tasks
run.errors                                # {task name: error}
run.tasks                                 # {task name: its status, error, times, ...}
run.workflow_id                           # for the UI, the client, replay
```

Which server and token: the same order as the client and the CLI (since
0.5.9 for the address - before, the builder always used
`http://localhost:8000` unless `api_url=` was given):

- address: `api_url=`, else `GLEITZEIT_API_URL`, else `http://localhost:8000`;
- token: `api_key=`, else `GLEITZEIT_API_TOKEN`, else `auth.token` in the
  configuration (`GLEITZEIT_CONFIG`, else `./gleitzeit.yaml`), else the token
  file (`GLEITZEIT_TOKEN_FILE`, else `~/.gleitzeit/api_token`)
  ([authentication](authentication.md)).

This holds for `run`, `submit`, `run_file` and the run's later calls
(`run.report`, ...).

`run()` submits, waits up to `timeout` seconds (default 300) and collects the
results. A run that is still going then has the status `"timeout"` - it goes
on running; look at it later in the UI or with the client. The statuses a run
can end in: `completed`, `completed_with_skips` (a branch was skipped),
`completed_with_warnings` (a loop reached its limit without meeting its
`until`), `completed_with_failures` (a join rule tolerated a failure),
`failed`, `cancelled`.

Results that are dicts can be read as attributes (`run["say"].stdout`), also
the dicts in a map's list. `run()` works in scripts and in Jupyter (where an
event loop is already running). The URL defaults to `http://localhost:8000`,
the token is found as for the client (`GLEITZEIT_API_TOKEN`, `auth.token` in
`gleitzeit.yaml`, `~/.gleitzeit/api_token`).

Workflow files (YAML or JSON) run the same way and return the same `Run`:

```python
run = gz.run_file("examples/yaml/claude_text.yaml", timeout=600)
run = await gz.run_file_async("hello.yaml")      # in async code
```

## Auditing a run

Every run records its graph as a hash-chained history: the workflow as
submitted, then each map expansion, loop iteration and task added at run time,
with its cause. The client reads it, checks it, and replays or resumes runs:

```python
import asyncio
from gleitzeit.client import GleitzeitClient

async def audit(workflow_id):
    async with GleitzeitClient() as client:
        history = await client.get_workflow_history(workflow_id, verify=True)
        print("verified:", history["verified"])          # re-hashed: nothing was changed
        for version in history["versions"]:
            print(version["version"], version["cause"], version["tasks"])
        # 0 {'kind': 'submitted'} ['numbers', 'total']

asyncio.run(audit(run.workflow_id))
```

| | |
|---|---|
| `client.get_workflow_history(id, verify=True)` | the versions of the run's graph, each with its cause, tasks and content hash; `verified` |
| `client.get_workflow_graph(id, version=)` | the graph at a version: tasks, dependencies, which version added each |
| `client.replay_workflow(id, from_task=, workflow=)` | a new run linked to this one: `from_task` and everything after it runs again (or what changed in a corrected `workflow`); the rest reuses this run's results |
| `client.replay_workflow(id, ..., require_reuse=[names])` | the same replay, with the named tasks required to take this run's result: each one is reused, or it is refused (failed with the reason) before it can reach a handler, and never runs ([required reuse](features/replay.md#required-reuse)) |
| `client.get_required_reuse(id)` | for such a replay, live or archived: what became of each name (`reused`, `refused` with the reason, and the other outcomes), and `satisfied` when all were reused |
| `client.retry_workflow(id)` | resume a failed run after fixing the cause: its failed tasks run again, then the ones they blocked; completed tasks are not run again |
| `client.get_lineage(id)` | where the run comes from (the runs it was replayed from) and its replays |

The same is in the web UI (each run's History section) and in the
[run history](features/run_history.md) and [replay](features/replay.md) docs.
All of it in one runnable example - run, verify, change one prompt, replay
(only that step runs again), compare both runs:
[audit_and_replay.py](../examples/audit_and_replay.py).

## Errors

| | raised | when |
|---|---|---|
| `gz.DefinitionError` | while building (`run()`, `to_dict()`, ...), before anything is submitted | the workflow cannot be built as written: a result used as a value (`if total(x) > 3`), a task function using a variable of your script, a name used twice, a body that does not return its last task, a workflow without tasks |
| `gz.TaskFailed` | reading `run["name"]` or `run.result` | that task did not complete (failed, skipped, cancelled, ...) - or the run failed before any task ran; the message has the status and error |

A task that fails does not raise by itself: `run()` returns, `run.ok` is
False and `run.errors` says what went wrong:

```python
run = report.run()
if not run.ok:
    print(run.status, run.errors)   # failed {'total': '[TASK_EXECUTION_FAILED] Python execution failed: ...'}
```

A definition the server refuses (an unknown parameter in a `gz.custom(...)`
task, a `timeout` above 3600) also ends the run `failed`, with the reason in
`run.errors["(workflow)"]`.

## Walkthrough: an LLM pipeline

Fetch posts, summarise each one with a local model - all in parallel - and
combine the summaries:

```python
import gleitzeit as gz


def ask(prompt, name):
    """A helper that adds a task: one call to the local model."""
    return gz.ollama(prompt, "qwen3.5:4b", think=False, timeout=180, retry=2, name=name)


def summarise(post):
    return ask(f"Summarise this post in one sentence:\n\n{post}", name="summary")


@gz.task
def pick(posts, count):
    return [{"title": p["title"], "body": p["body"]} for p in posts[:count]]


@gz.task
def report(summaries):
    return "\n".join(f"- {s['response'].strip()}" for s in summaries)


@gz.workflow
def digest(count=3):
    """Fetch posts, summarise each in parallel, combine."""
    posts = pick(gz.http("https://jsonplaceholder.typicode.com/posts"), count)
    summaries = gz.map(summarise, posts)
    return report(summaries)


run = digest.run(count=3)
print(run.result)
```

What happens:

- **The graph:** `http` -> `pick` -> `summary[0]`, `summary[1]`, `summary[2]`
  (in parallel) -> `report`. Nobody wrote `depends_on` - it follows from what is
  passed where. How many summaries there are is decided when `pick` has run.
- **`ask()` is a plain helper function**, not a task: it only adds an
  `ollama` task, so it reads like a task type of its own. For another model,
  change only the helper - `gz.openai(prompt, "gemma-4-31b-it",
  endpoint="gemini")`, or the Claude Code CLI through `gz.shell("claude",
  "-p", prompt, ...)`.
- **Retries:** `retry=2` repeats a summary that fails transiently (e.g. a
  timeout); a failing `pick` (an error in the code) fails at once.
- **Afterwards:** the run is in the UI with each step's input and output, and
  its history shows the map adding the three summaries after `pick`. The run
  can be replayed from `report` with a changed format - the posts and the
  summaries are reused (`client.replay_workflow(run.workflow_id,
  from_task="report")`).

## More examples

- [examples/python_workflows.py](../examples/python_workflows.py):
  sequential and parallel tasks, dynamic workflows, shell tasks, failures, YAML.
- [examples/](../examples/README.md): the agentic patterns -
  as workflow files with Claude ([examples/yaml/](../examples/yaml/README.md)),
  in Python with a local model or Gemma 4 (`local_models.py`,
  `--model openai:gemma-4-31b-it`); and, in Python with a local model, audit and replay
  (`audit_and_replay.py`), a debate (`debate.py`), a supervisor with
  specialist agents (`supervisor.py`) and RAG with embeddings, citations
  and a grounding check (`rag.py`).
