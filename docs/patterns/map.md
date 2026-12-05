# Map: one task per item

Run the same task for every item of a list - one agent per document, one
request per customer - in parallel, and collect the results in order.

```yaml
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
timeout, and its dependencies (so they get the same `inputs`).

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

## Not yet

- Loops with a limit (the same mechanism) come next.
- In the Python API (`@gleitzeit.workflow`) maps are not available yet.
