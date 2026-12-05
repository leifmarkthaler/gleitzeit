# Using Gleitzeit from Python

Two levels, both through the API (with the API token):

- **Workflows as Python functions** - `@gleitzeit.task`, `@gleitzeit.workflow`
  and task helpers (`shell`, `http`, ...). For writing and running workflows.
- **`GleitzeitClient`** - the complete API: submit definitions, status, events,
  cancel, resume, replay, lineage, metrics. See [CLIENT_GUIDE.md](CLIENT_GUIDE.md).

Both produce and run the same thing as a YAML file
([workflows.md](workflows.md)). `import gleitzeit` and `import gleitzeit as gz`
are the same module; the examples use both.

## Workflows as functions

```python
import gleitzeit
from gleitzeit import shell

@gleitzeit.task
def load():
    return {"rows": [1, 2, 3]}

@gleitzeit.task
def total(data, factor=1):
    return sum(data["rows"]) * factor

@gleitzeit.workflow
def report(factor=2):
    t = total(load(), factor=factor)          # load's result goes into total
    shell("echo", f"total: {t}", name="say")    # ... and total's into the command

run = report.run(factor=3)                    # submit, wait, collect
print(run["total"])                           # 18
print(run["say"].stdout)                      # total: 18
```

### How it works

`report.run()` calls the workflow function **once, locally**, only to record
which tasks exist. Calling a task there does not run it - it returns a
**reference** to its future result (`${load}`). Passing a reference to another
task, or putting it into a string, makes that task depend on it. The recorded
graph is an ordinary workflow definition:

```python
report.to_dict(factor=3)    # {"name": "report", "tasks": [{"name": "load", ...}, ...]}
report.to_yaml(factor=3)    # the same as YAML - `gleitzeit submit` runs it
```

Gleitzeit then runs it like any other workflow: on the workers, with retries,
in the UI, archived, replayable.

The workflow's name is the function's name and its docstring the
description; `@gleitzeit.workflow(name="nightly-report", description="...")`
sets them.

### The one rule

Inside a workflow function results are references, not values - nothing has
run yet. So `if total(data) > 10:` or `for row in load():` cannot work (you get
a `DefinitionError` saying so). Decide inside a task instead. Plain Python
values are fine: loops over arguments of the workflow build tasks dynamically:

```python
@gleitzeit.workflow
def word_counts(texts):
    for i, text in enumerate(texts):
        word_count(text, name=f"count_{i}")
```

## Tasks

### `@gleitzeit.task` - a Python function

```python
@gleitzeit.task(timeout=120, retry=2, env={"MODE": "fast"})
def total(data, factor=1):
    return sum(data["rows"]) * factor
```

The function's source code is sent and runs on a worker as a Python task; its
return value (JSON) is the result. It gets **its arguments, builtins and the
modules imported at the top of your file** (sent as `import` lines) - not other
variables, functions or classes of your script. Using one is refused when the
task is defined, with the name. Import other things inside the function.

Arguments are JSON values or references. `total.fn(...)` calls the plain
function - for tests, no Gleitzeit needed.

A task's name is its function name (`count`, `count_2`, ... when used several
times); pass `name=` to choose: `total(data, name="sum_a")`, or set a default
with `@gleitzeit.task(name=...)`. Two tasks with the same explicit name are a
`DefinitionError`.

### Other task types

| | Task type | Result |
|---|---|---|
| `shell(command, *args, stdin=, env=, cwd=, parse=, ok_exit_codes=)` | a command-line program ([shell](handlers/shell.md)) | `.stdout`, `.stderr`, `.exit_code` |
| `http(url, method="get", headers=, json=, ...)` | an HTTP request ([http](handlers/http.md)) | the response |
| `ollama(prompt, model, ...)` | a local LLM ([ollama](handlers/ollama.md)); with `tools=[...]` (task functions) the chat API with tool calling | `.response`; with tools `.message` (`.tool_calls` or `.content`) |
| `openai(prompt, model, endpoint=, tools=, system=, ...)` | an OpenAI-compatible service: Gemini / Gemma 4, OpenAI, vLLM, ... ([openai](handlers/openai.md)) | `.response`, `.message` (`.tool_calls`) |
| `python(code, env=, **inputs)` | Python code as text ([python](handlers/python.md)); keyword arguments arrive in `inputs` | `result` |
| `custom(type, method=, **params)` | any task type, e.g. `custom("timer", method="timer/sleep", duration=5)` or `custom("vllm", ...)` | |

All of them, and task functions, accept `name=`, `depends_on=[...]` (order
without passing data) and `join=`, `optional=`, `cancel_remaining=`
([join rules](patterns/join_rules.md)). The task types also take `timeout=`
(seconds, 1-3600; default: the handler's configured default, else 300) and
`retry=` (the number of retries of transient errors) - for task functions
these go on the decorator.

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
`${workflow.name}` are filled in at run time, as in YAML - e.g. for a planner
task that adds tasks to its own run with `client.add_tasks`.

## Map, loops and join rules

The same as in YAML ([map](patterns/map.md), [loops](patterns/loop.md),
[join rules](patterns/join_rules.md)), as functions - `import gleitzeit as gz`:

```python
import gleitzeit as gz

@gz.workflow
def research(topic):
    questions = decompose(topic)
    findings = gz.map(investigate, questions)          # one task per question, results in order
    report = synthesize(findings)

    return gz.loop(review, start=report,               # review(report), review(...) ...
                   until="approved == True",          # a field of review's result
                   max_iterations=3)

run = research.run("Spinal infections")
print(run.result)                                      # what the workflow returned
```

| | |
|---|---|
| `gz.map(fn, items, ...)` | one task per element of `items` (a result, a field of it, or a list), in parallel; the result is the list of results, in order. `fn` is a `@gz.task` (the element goes to its first parameter not given) or any function adding tasks for one element and returning its last: `gz.map(lambda doc: gz.shell("claude", "-p", f"Summarise {doc}"), docs)`, several tasks, or a `gz.loop` / `gz.map` (nesting). Other arguments are the same for every element; `gz.item_index` is the position. `max_items=` (default 100, up to 1000), `join=`, `cancel_remaining=`, `name=` |
| `gz.loop(body, start=, until=, max_iterations=, on_limit=, name=)` | `body` is a `@gz.task` (called with the previous result) or a function that adds the iteration's tasks and returns its last one; `previous` is its argument (iteration 1: `start`), `gz.iteration` the number. `until` is an expression over the iteration's result fields (`approved == True`) or its tasks by name (`critique.approved == True`); the loop's result is the last iteration's |
| `join=`, `optional=`, `cancel_remaining=` | on every task. With a rule that lets a task run without all of its dependencies (`all_done`, `any_succeeded`, ...), an argument that is another task's result is `None` if that task did not complete |
| `return` in the workflow function | `run.result` is that task's result |

A loop body with several tasks:

```python
def improve(previous):
    notes = critique(previous)
    return revise(previous, notes)          # the iteration's result

final = gz.loop(improve, start=draft(), until="critique.approved == True", max_iterations=3)
```

Several tasks per element, and maps and loops inside each other (up to 3
levels):

```python
def investigate(q):
    return write_up(notes_on(topic, q))     # the element's result: its last task
answers = gz.map(investigate, questions, join="all_done")   # a failure stays in its element

def rnd(previous):
    return merge(gz.map(ask, models), previous)      # a map in every iteration
final = gz.loop(rnd, start="", max_iterations=3)
```

Each element's tasks get the element's position as a suffix: `write_up[0]`,
`write_up[1]`, ...; loop iterations `critique#1`, `critique#2`; nested ones
combine both (`revise[0]#2`: iteration 2 of the loop for element 0). These names show up in the UI, in `run.tasks` and in
`run.results`; the map's own name (`investigate`) holds the list. Tasks inside
a body are not visible outside it - use the map's / loop's result.

The element is a placeholder (`${item}`), filled in per element - and
`gz.item` is the same placeholder, `gz.item_index` the position. In a map
nested inside `fn` it means the inner map's element, also where you pass the
outer function's argument. To use the outer element in an inner map, make it
a task's result first:

```python
def per_question(q):
    question = keep(q)                                    # the outer element, as a result
    return gz.map(lambda m: ask(question, m), models)     # ask(q, m) would get m twice
answers = gz.map(per_question, questions)                 # [[q1 x each model], [q2 x ...]]
```

A map is limited to `max_items` elements (default 100, up to 1000); a longer
list fails the map task, naming the number. A map with a body is the same as
`map:` with `tasks:` in YAML ([map.md](patterns/map.md#several-tasks-per-item));
`to_yaml()` shows it.

### Combinators

Common multi-agent patterns as functions - each returns a result you pass on
like any other, and each is built from the pieces above (map, join rules,
validation, signals), so YAML can do the same:

```python
answer   = gz.first(ask, ["haiku", "sonnet"])          # a race: the first answer, the others stop
answer   = gz.first(ask_claude(q), ask_local(q))       # ... also between different tasks
verdicts = gz.quorum(2, judge, [draft, draft, draft])  # the first 2 of 3 judgements
results  = gz.all(a(), b(), c(), tolerate=True)        # all of them; a failed one is None
decision = gz.approval("publish-post", after=draft)    # waits for: gleitzeit signal send <run> publish-post
reply    = gz.when("category == 'bug'", ticket,        # decided at run time
                   then=file_bug, otherwise=answer)
```

| | result | built from |
|---|---|---|
| `gz.first(fn, items)` / `gz.first(*results)` | the first result that completes; the others are stopped | map or tasks + `first_succeeded` + `cancel_remaining` |
| `gz.quorum(n, fn, items)` / `gz.quorum(n, *results)` | the first `n` results (a list); the others are stopped (`cancel_remaining=False` lets them finish) | `{min_succeeded: n}` |
| `gz.all(*results, tolerate=False)` | the results as a list, in order; with `tolerate=True` a failed one is `None` and the run continues (`completed_with_failures`) | `all_done` |
| `gz.approval(signal, after=, timeout=86400)` | the signal's payload; the run is `waiting` until it arrives (`gleitzeit signal send`, `client.send_signal`) | `signal/wait` |
| `gz.when(condition, value, then=, otherwise=)` | the result of the branch that ran; the condition is over the value's fields (`"score > 0.8"`) or `value` itself; without `otherwise` it is skipped when false | validation tasks (skip) + `any_succeeded` |
| `gz.agent(decide, tools=[...], question=, max_rounds=)` | an agent loop: each round `decide(state)` asks the model for `{"tool", "input"}` or `done`; the chosen tool runs as its own task; the result is the last state (`answer`, `steps`) - [agent loop](patterns/agent.md) | a loop with a routed body |
| `gz.tool_specs(tools)` | tool definitions for a model's tool calling (name, docstring, first parameter) - what `ollama(..., tools=...)` sends | |

`then` / `otherwise` are a `@gz.task` (called with the value) or a function
that adds tasks and returns the branch's result.

## Running

```python
run = report.run(api_url="http://server:8000", api_key="...", timeout=600)
run = await report.run_async()            # in async code
workflow_id = report.submit()             # don't wait (submit_async in async code)

run.status                                # "completed", "completed_with_skips", "failed", ... ("timeout")
run.ok                                    # finished without failure (completed, also with skips)
run["say"]                                # a result; TaskFailed if that task did not complete
run.result                                # the result of what the workflow function returned
run.results                               # {task name: result} of the completed tasks
run.errors                                # {task name: error}
run.tasks                                 # {task name: its status, error, times, ...}
run.workflow_id                           # for the UI, the client, replay
```

`run()` submits, waits up to `timeout` seconds (default 300) and collects the
results. A run that is still going then has the status `"timeout"` - it goes
on running; look at it later in the UI or with the client. The statuses a run
can end in: `completed`, `completed_with_skips` (a check skipped a branch),
`completed_with_failures` (a join rule tolerated a failure), `failed`,
`cancelled`.

Results that are dicts can be read as attributes (`run["say"].stdout`), also
the dicts in a map's list. `run()` works in scripts and in Jupyter (where an
event loop is already running). The URL defaults to `http://localhost:8000`,
the token is found as for the client (`GLEITZEIT_API_TOKEN`, `auth.token` in
`gleitzeit.yaml`, `~/.gleitzeit/api_token`).

Workflow files (YAML or JSON) run the same way and return the same `Run`:

```python
run = gleitzeit.run_file("examples/claude_text_workflow.yaml", timeout=600)
print(run["edit"].stdout)
run = await gleitzeit.run_file_async("hello.yaml")      # in async code
```

## Errors

| | raised | when |
|---|---|---|
| `gleitzeit.DefinitionError` | while building (`run()`, `to_dict()`, ...), before anything is submitted | the workflow cannot be built as written: a result used as a value (`if total(x) > 3`), a task function using a variable of your script, a name used twice, a body that does not return its last task, a workflow without tasks |
| `gleitzeit.TaskFailed` | reading `run["name"]` or `run.result` | that task did not complete (failed, skipped, cancelled, ...); the message has its status and error |

A task that fails does not raise by itself: `run()` returns, `run.ok` is
False and `run.errors` says what went wrong:

```python
run = report.run()
if not run.ok:
    print(run.status, run.errors)   # failed {'total': '[TASK_EXECUTION_FAILED] Python execution failed: ...'}
```

A definition the server refuses (an unknown parameter in a `custom(...)`
task, a `timeout` above 3600) also ends the run `failed`, with the reason in
`run.errors["(workflow)"]`.

## Walkthrough: an LLM pipeline

Fetch posts, summarise each one with Claude - all in parallel - and combine
the summaries. It uses the Claude Code CLI through `shell` (installed and logged
in); `ollama(...)` works the same way with a local model.

```python
import gleitzeit
from gleitzeit import http, shell


def claude(prompt, name):
    """A helper that adds a task: one Claude Code CLI call, text only."""
    return shell("claude", "-p", prompt, "--model", "haiku", "--tools", "",
                 name=name, timeout=180, retry=2)


@gleitzeit.task
def pick(posts, count):
    return [{"title": p["title"], "body": p["body"]} for p in posts[:count]]


@gleitzeit.task
def report(summaries):
    return "\n".join(f"- {s['stdout']}" for s in summaries)


@gleitzeit.workflow
def digest(count=3):
    """Fetch posts, summarise each with Claude in parallel, combine."""
    posts = pick(http("https://jsonplaceholder.typicode.com/posts"), count)
    summaries = [
        claude(f"Summarise this post in one sentence:\n\n{posts[i]}", name=f"summary_{i}")
        for i in range(count)
    ]
    report(summaries)


run = digest.run(count=3)
print(run["report"])
```

What happens:

- **The graph:** `http` -> `pick` -> `summary_0`, `summary_1`, `summary_2` (in
  parallel) -> `report`. Nobody wrote `depends_on` - it follows from what is
  passed where.
- **`claude()` is a plain helper function**, not a task: it only calls
  `shell(...)`, so it can be used like a task type of its own.
- **`posts[i]`** is `${pick.0}`, `${pick.1}`, ... - one post each. The loop runs
  while the graph is built; `count` is an ordinary value.
- **`report(summaries)`** gets a list of three references and receives three
  results.
- **Retries:** `retry=2` repeats a summary that fails transiently (e.g. a
  timeout); a failing `pick` (an error in the code) fails at once.
- **Afterwards:** the run is in the UI with each step's input and output. A
  summary can be replayed alone, or the run re-run from `pick` with a changed
  prompt - the fetched posts are reused (see [features/replay.md](features/replay.md)).

## More examples

[examples/11_python_workflows.py](../examples/11_python_workflows.py):
sequential and parallel tasks, dynamic workflows, shell tasks, failures, YAML.
