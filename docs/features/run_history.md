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
    print(added["version"], added["tasks"])    # 1 [{'key': 'summarise_a', ...}, ...]
```

`POST /workflows/{id}/tasks` with `{"tasks": [...], "author": "planner"}`.

- Tasks are written as in a definition. They may depend on **existing tasks**
  (by the ids you gave them) and on each other; `${task.field}` and join rules
  work as usual.
- A task whose dependencies are already complete **runs at once**; the others
  run when their join rules allow.
- The whole graph is validated as it will be: task types and parameters,
  references, cycles, join rules. Ids must be new and must not contain `[` or
  `#` (reserved for map and loop instances). Nothing is added if anything is
  invalid - the error lists every problem.
- Only for a **running, waiting or scheduled** workflow. A finished one is
  continued by [resume](replay.md) (failed) or [replay](replay.md) (a new
  run). Adding and finishing exclude each other: tasks are added before the
  run finishes, or not at all.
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
| `GET /workflows/{id}/history` | the versions: cause (`submitted`, `added` + author), time, tasks, commit |
| `GET /workflows/{id}/history?verify=true` | + re-hashes everything and compares with the backup |
| `GET /workflows/{id}/graph?version=N` | the tasks at a version (default: the latest), with `depends_on`, `origin` and the version that added each |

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

## Not yet

- (Map and loops are built on the same commits: [patterns/map.md](../patterns/map.md), [patterns/loop.md](../patterns/loop.md) - each expansion or iteration is a commit with cause `map` / `loop`.)
- In the Python API (`@gleitzeit.workflow`) adding tasks to a running run is
  not available yet; use the client.
- Replays start from v0; replaying from a later version comes later.

Design: [docs/design/control-flow.md](../design/control-flow.md).
