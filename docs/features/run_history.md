# Adding tasks to a running workflow, and its history

A workflow's graph is not fixed: while it runs, an agent that plans the next
steps - or a person fixing a run without restarting it - can **add tasks**.
Every addition is recorded as a new **version** of the run's graph, with who
added it and when. Nothing is ever changed or removed: the history is
append-only, content-addressed and can be verified.

```
v0  submitted                     find_sources, wait_for_plan
v1  tasks added by planner        summarise_a, summarise_b
v2  tasks added by planner        report
```

## Adding tasks

```python
async with GleitzeitClient() as client:
    added = await client.add_tasks(workflow_id, [
        {"name": "summarise_a", "type": "python", "depends_on": ["find_sources"],
         "params": {"code": "result = summarise(inputs['find_sources'][0])"}},
        {"name": "report", "type": "python", "depends_on": ["summarise_a"],
         "params": {"code": "result = inputs['summarise_a']"}},
    ], author="planner")
    print(added["version"], added["tasks"])    # 1 [{'name': 'summarise_a', 'task_id': ...}, ...]
```

`POST /workflows/{id}/tasks` with `{"tasks": [...], "author": "planner"}`.
`author` is the name the caller gives - not a checked identity (one API token
for everyone - [authentication](../authentication.md)).
The answer has the new `version`, its `commit`, the added `tasks` (`name`,
`task_id`) and any validation `warnings`.

- **Adding a task that is there already** with the same definition is
  accepted and changes nothing (`already` in the answer) - an agent whose
  call is retried, or replayed, adds nothing twice; the same name with
  another definition is refused (409). Concurrent adds of one task commit it
  once. A retry after an error answer (the tasks were committed, the answer
  was lost) starts them as well.
- Tasks are written as in a definition. They may depend on **existing tasks**
  (by their names) and on each other; `${task.field}` and join rules
  work as usual - with one exception: an added task may not
  `cancel_remaining` on tasks the run has already (it would stop work the
  definition started; 422). A tolerant join (`all_done`, `any_succeeded`,
  ...) tolerates failures of **added** tasks only: an agent's added subtasks
  may fail and its added summary still runs (the run ends
  `completed_with_failures`). A failure of the definition's own tasks counts
  as the definition says - what may fail is the definition's to decide, not
  an addition's - so a run whose definition task failed ends `failed` and the
  added task is blocked.
- A task whose dependencies are already complete **runs at once**; the others
  run when their join rules allow.
- The whole graph is validated as it will be: task types and parameters,
  references, cycles, join rules. Names must be new (see above) and must not contain `[`
  or `#` (reserved for map and loop instances). Nothing is added if anything is
  invalid - the error lists every problem (HTTP 422 with an `errors` list).
- Only for a **running, waiting or scheduled** workflow. A finished one is
  continued by [resume](replay.md) (failed) or [replay](replay.md) (a new
  run); adding to a finished or archived run answers 409. Adding and
  finishing exclude each other: tasks are added before the run finishes, or
  not at all.
- An added task can also release a run that waits - e.g. a `signal/send` for
  a task stuck in `signal/wait`.

## The history

```python
versions = await client.get_workflow_history(workflow_id)
check = await client.get_workflow_history(workflow_id, verify=True)
graph_v0 = await client.get_workflow_graph(workflow_id, version=0)
```

| API | |
|---|---|
| `GET /workflows/{id}/history` | the versions: cause, time, tasks, commit |
| `GET /workflows/{id}/history?verify=true` | + `verified`, `problems` and `backup` (re-hashes everything and compares with the backup) |
| `GET /workflows/{id}/graph?version=N` | the tasks at a version (default: the latest), with `depends_on`, `join`, `map` / `max_items`, `instance_of` / `item_index`, `scope`, `origin` and the version that added each |

A commit's cause says why it exists:

| `cause.kind` | |
|---|---|
| `submitted` | v0, the definition as submitted |
| `added` | tasks added through the API or client, with `author` |
| `map` | a map expanded into its items (`task`, `items`; `tasks` too when an item is a chain of several tasks) |
| `loop` | a loop's next iteration |

`map` and `loop` causes also name the task whose completion triggered them
(`"after": "revise#1"`) and, for nested maps and loops, the `scope` - where
the node sits (outermost first, e.g. `[{"kind": "loop", "task": "improve",
"iteration": 2}]`). So "why does this node exist" is answered by the history
alone.

With `verify=True` the client returns the whole answer
(`{"versions", "verified", "problems", "backup"}`), otherwise only the list of
versions.

The workflow page in the UI shows the history (when tasks were added) and
whether it verified.

Works for archived runs as well - the archive keeps the history.

## How it is stored

- **v0** is the definition as submitted (without the run id: the same
  definition has the same address in every run) and one *node* per task.
- Every addition is a **commit**: its parent, its nodes, its cause, its time.
- Every object is addressed by the **sha256 of its canonical JSON** (sorted
  keys, no whitespace). A commit names its parent and its nodes by address -
  a hash chain: changing anything afterwards changes every address after it.
- Execution - status, attempts, results - is attached to the tasks and never
  part of a hash: commits say what should run, execution what happened.

In Redis per run: `graph:objects`, `graph:commits`, `graph:nodes` (and
`graph_head` / `graph_version` in the run state). A commit is one atomic
script: it applies only if the history has not moved meanwhile and the run is
still active, and adds the tasks to the dependency index, the task index and
the counters in the same step.

## Backup and verification

With the archive enabled (filesystem or S3), every commit is copied to the
archive store within seconds - through an outbox entry written in the same
atomic step as the commit, so none can be missed:

```
objects/sha256/ab/cdef...     definitions, nodes, commits (written once)
refs/runs/<run id>.json       the run's latest commit
```

`verify=true` re-hashes the history and compares the run's latest commit with
the backed-up ref - an external copy of the chain head:

| `backup.state` | meaning |
|---|---|
| `in_sync` | the backup has the latest version |
| `behind` | the backup has not caught up yet (seconds) |
| `differs` | the history no longer contains the backed-up head - it was altered (reported as a problem) |

`/system/metrics` → `history_backup` shows how many commits wait for backup
and the age of the oldest - a stuck backup is visible. If the bucket uses S3
Object Lock (set up on the bucket, not by Gleitzeit), backed-up objects cannot
be altered even with the store's credentials.

Maps and loops are built on the same commits:
[patterns/map.md](../patterns/map.md), [patterns/loop.md](../patterns/loop.md).

A finished run is replayed from any of its versions: [replay.md](replay.md).

## Not yet

- In the Python API (`@gleitzeit.workflow`) adding tasks to a running run is
  not available yet; use the client.


Design: [docs/decisions/control-flow.md](../decisions/control-flow.md).
