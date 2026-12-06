# Map: one task per item

Run the same task for every item of a list - one agent per document, one
request per customer - in parallel, and collect the results in order. The
other task fields are in [workflows.md](../workflows.md).

```yaml
name: map-example
tasks:
  - name: find_documents
    type: python
    params:
      code: |
        import pathlib
        result = sorted(str(p) for p in pathlib.Path("docs").glob("*.md"))

  - name: summarise                       # one task per document
    depends_on: [find_documents]
    map: ${find_documents}              # the list (or ${task.field}, or a literal list)
    max_items: 50                       # optional, default 100: a run stays bounded
    type: shell
    params:
      command: claude
      args: [-p, "Summarise ${item}", --tools, ""]

  - name: index                           # waits for all of them
    depends_on: [summarise]
    type: python
    params:
      code: result = len(inputs["summarise"])
```

## How it runs

1. When `summarise`'s dependencies are done, its list is resolved and one task
   per item is added to the run: `summarise[0]`, `summarise[1]`, ... - a new
   version of the run's graph ([run history](../features/run_history.md),
   cause `map`).
2. In each of them `${item}` is the element and `${item_index}` its position
   (0, 1, ...). `${item.field}` takes a field of a dict element. A whole
   value (`inputs: {doc: "${item}"}`) keeps its type; inside text it becomes
   text.
3. `summarise` itself waits for its instances (status `mapping`) and then
   completes with their **results in item order**. `${summarise}` /
   `inputs["summarise"]` downstream is that list.

The instances have the map task's type, method, parameters, retry and
timeout (with a body: each body task's own), and its dependencies (so they
get the same `inputs`). They do not inherit `join`, `optional` or
`cancel_remaining` - those belong to the map task.

In Python tasks pass the element through `inputs` - not into the code text:

```yaml
  - name: score
    depends_on: [customers]
    map: ${customers}
    max_items: 200
    type: python
    params:
      inputs: {customer: "${item}", position: "${item_index}"}
      code: result = score(inputs["customer"])
```

## Failures and join rules

A map's `join` rule applies to its instances:

| `join` on the map task | the map completes when | a failed item |
|---|---|---|
| (default) `all_succeeded` | every item completed | fails the run |
| `all_done` | every item finished | `None` in the list; the run ends `completed_with_failures` |
| `{min_succeeded: N}` | N items completed | `None` for the others |
| `first_succeeded` | the first item completed | `None` for the others |

With `min_succeeded` / `first_succeeded`, `cancel_remaining: true` stops the
items still running once the map has what it needs (e.g. ask three models,
take the first answer):

```yaml
  - name: answer
    map: [model-a, model-b, model-c]
    max_items: 3
    join: first_succeeded
    cancel_remaining: true
    type: shell
    params: {command: ask, args: ["--model", "${item}", "What is ...?"]}
```

## Limits and edge cases

- **Zero items:** the map completes with `[]` at once; tasks after it run.
- **More than `max_items`** (default 100, up to 1000), or the value is not a
  list: the map task fails, naming the number of items.
- Items are part of the run's history (each instance's parameters are
  recorded with the item put in) - keep them small: pass paths or ids, not
  whole documents.
- Instance names end in `[n]`; `[` and `#` are reserved in task names.
- Instances count toward the run's task limit
  (`GLEITZEIT_MAX_TASKS_PER_WORKFLOW`, 10000); a map that would pass it fails.
- `optional: true` on a map task is allowed, like on any task.

## Rules checked at submit

- `map` is `${task}`, `${task.field}` or a literal list; the task it names
  must be in `depends_on`.
- `max_items` is a whole number from 1 to 1000; a literal list longer than
  `max_items` is an error.
- `${item}` / `${item_index}` outside a map is only a warning - it stays as
  text.
- A map with a body has no `type`, `method`, `params`, `timeout` or `retry`
  of its own (an error) - put them on its tasks. Body tasks may depend on
  other body tasks and on the map's own dependencies; exactly one of them is
  final; their names are unique in the whole run.

## Several tasks per item

With `tasks:` instead of parameters, every item runs a small chain (a body):

```yaml
  - name: per_question
    depends_on: [questions]
    map: ${questions}
    tasks:
      - name: research
        type: python
        params: {code: "...", inputs: {q: "${item}"}}
      - name: write
        depends_on: [research]
        type: python
        params: {code: "...", inputs: {notes: "${research.notes}", i: "${item_index}"}}
```

Each item gets `research[0]` -> `write[0]`, `research[1]` -> `write[1]`, ...
The item's result is the body's final task's (the one no other body task
depends on - there must be exactly one); the map waits for those. Inside the
body, tasks refer to each other by the names written (`${research}`,
`inputs["research"]`); tasks outside the body by their names as usual.
Body task names must be unique in the whole run.

With a tolerant join (`join: all_done`, `min_succeeded`, ...) a failure or
cancel inside an item stays in that item: the item is `None`, what the
failure blocks there is absorbed, other items go on, the run ends
`completed_with_failures`.

## Nesting

A body may contain a loop or another map, up to 3 levels deep: a loop per
item (`grow[0]#2`), a map per loop iteration (`fan#2[1]`), a loop in a loop
(`inc#1#3`). Each level keeps its own placeholders - in a nested map
`${item}` is the inner element, in a nested loop `${previous}` and
`${iteration}` are the inner loop's. A nested loop's `until` uses the names as
written. Every task's `scope` (in the run graph) lists the levels it sits in.

A nested map can take its list from the outer element: `map: ${item}` (the
element is a list) or `map: ${item.words}` (a field of it). Outside a map's
body, `${item}` is not defined - there a map takes its list from a task.

### Larger systems

Three levels hold most designs: per item, a loop, and inside it a map. When
a system needs more, a deeper part is usually a unit of its own - make it a
workflow of its own, and let a short Python script run the workflows one
after another (or side by side), passing results on:

```python
import asyncio
import gleitzeit as gz

async def main(topic):
    plan = await outline.run_async(topic)                     # one run
    chapters = await asyncio.gather(*(write_chapter.run_async(c)
                                      for c in plan.result))  # one run per chapter, in parallel
    return await edit.run_async([c.result for c in chapters])

asyncio.run(main("message queues"))
```

Each run has its own history, can be replayed on its own and stays small;
the script is the outer level. Within one workflow, a planner
([planner.md](planner.md)) or an agent ([agent.md](agent.md)) adds the work
it decides on at run time - without adding levels.

## In Python

```python
import gleitzeit as gz

@gz.workflow
def research(topic, questions):
    def investigate(q):                                  # several tasks per element
        return write_up(notes_on(topic, q), gz.item_index)
    answers = gz.map(investigate, questions, join="all_done")

    def polish(doc):                                     # a loop per element
        return gz.loop(lambda prev: improve(prev), start=doc, until="improve.ok == True",
                       max_iterations=3)
    return gz.map(polish, answers)
```

`fn` returns the element's result - its last task. In a map nested inside
`fn`, `gz.item` is the inner map's element (to use the outer one there, pass
it into a task of the outer body first). See [PYTHON_API.md](../PYTHON_API.md).
