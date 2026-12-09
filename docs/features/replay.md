# Replay, attempts and lineage

Gleitzeit records what every task attempt received and how it ended, and can
replay a finished workflow - or a single task - as a **new run linked to the
original**. The original run is never changed: runs can be compared, and the
history stays intact for auditing.

| Need | Use |
|---|---|
| A task failed for a temporary reason (service down, fixed now) - continue the run | **Retry**: `POST /workflows/{id}/retry` (in place, see below) |
| Run a finished workflow again, from a task onwards, or with corrected code | **Workflow replay**: `POST /workflows/{id}/replay` |
| Debug one task with exactly the input it got | **Task replay**: `POST /tasks/{id}/replay` |
| What did a task receive, how often did it run, what failed? | **Attempts**: `GET /tasks/{id}/attempts` |
| Where does a run come from, what was replayed? | **Lineage**: `GET /workflows/{id}/lineage` |
| What came out differently, and where did it start? | **Diff**: `gleitzeit diff <replay>` - [diff.md](diff.md) |

## Recording

For every attempt the execution worker records (`core/task_record.py`):

- an **attempt entry**: number, execution id, worker, start/end, status
  (`completed`, `failed`, `scheduled`, `waiting`) and the error of a failed one.

The **input** - the task's parameters as the handler received them, with
`${...}` references and `inputs` from upstream tasks filled in - is not copied:
it is reconstructed from the stored definition and the upstream results with
the same code the DependencyWorker uses before starting a task. Results of
completed tasks never change, so this is exact, and large inputs (LLM contexts,
documents) are not stored again per task and attempt. `input_missing` lists
upstream results that are no longer available.

Automatic retries of transient errors show up as separate attempts. Results stay
where they were (one per task).

```python
record = await client.get_task_attempts(task_id)
record["input"]        # {'code': ..., 'inputs': {'load': {'rows': 3}}}
record["attempts"]     # [{'attempt': 1, 'status': 'failed', 'error': 'HTTP 503 ...'}, ...]
```

## Large values

A result larger than `storage.blob_threshold_kb` (64 KB) is stored once as a blob
(`{shard:N}:blob:<run>:sha256:...`; identical content in a run is stored once)
and everything else - the task state, messages, events, the parameters of the
tasks that use it, recorded inputs - carries a reference
`{"$blob": "sha256:...", "size": ..., "run": ...}`. Handlers always receive the
real value, and `GET /tasks/{id}/result` (`client.get_task_result`) returns it.
A single value above `storage.max_value_mb` (50 MB) makes the task fail.

## Workflow replay

```python
r = await client.replay_workflow(workflow_id)                          # everything again
r = await client.replay_workflow(workflow_id, from_task="transform")   # from a task onwards
r = await client.replay_workflow(workflow_id, workflow=fixed_definition)  # with corrected code
r["workflow_id"]   # the new run;  r["rerun"], r["reused"]: which tasks run / are reused
```

Only finished workflows (`completed`, `completed_with_skips`,
`completed_with_failures`, `failed`, `cancelled`) can be replayed. A replay
starts from the definition as submitted (v0 of the [run history](run_history.md)),
not from tasks added while the run was running. Map bodies and loops are
replayed like any other task; their instances are created again. Which tasks
run again:

- the task given as `from_task`,
- every task whose definition changed (protocol, method, params, dependencies;
  for a map or loop also its list, limits, join rule and the tasks of its
  body) and every new task,
- every validation task (cheap to re-evaluate; keeps skip/block decisions right),
- every task that did not complete in the original run - and every map or
  loop with an instance that failed or was cancelled (a tolerant join,
  `all_done`, completes with `None` for it): it runs again, its completed
  instances are reused one by one, so only the gaps run,
- and everything downstream of any of these.

All other tasks are **reused**: they get the original's result and are not run
again (their task shows `reused_from: <workflow>/<task>`). Without `from_task`
and without changes, everything runs again.

**Inside a map or loop that runs again** (its body changed, or something it
depends on), each instance - `fetch[3]`, `critique#2` - is reused on its own
when the task of the same name in the original run completed with the same
type and the same input. A corrected `parse` in a map of `fetch -> parse`
runs every `parse[i]` again but no `fetch[i]`; an item that changed runs
its instances again, the others are reused. The input compared is the one
the handler reads: for a Python task its `inputs` (every dependency's
result) are part of it, for other task types they are not - a changed list
is a changed input for a Python instance, not for a shell or HTTP one. Not
reused: validation tasks, and instances of an original that is in the
archive (only runs in Redis are compared).

With a changed definition, the new run is marked `replay_definition_changed` and
the lineage lists the changed, added and removed tasks.

## Task replay

```python
r = await client.replay_task(task_id)                                   # same input
r = await client.replay_task(task_id, params={"code": "result = ..."})  # changed parameters
```

Runs one task on its own - a new one-task run - with exactly the recorded input
(`params` is merged over it). It runs once, without automatic retries, so a
failure shows as it is. Needs the upstream results of the original run.

## Lineage

```python
lineage = await client.get_lineage(workflow_id)
lineage["ancestors"]   # the run(s) this one replays, oldest first
lineage["replays"]     # replays of this run
lineage["changes"]     # for a replay with a changed definition: changed/added/removed tasks
```

Every replay is also an event (`workflow:replayed`) in the original's timeline.

## In the web UI

- **Task page**: input and attempts, "Replay Task", "Replay Workflow From Here".
- **Workflow page**: "Replay Workflow" for finished runs; a "Replays" section
  shows what this run replays and its own replays.

## Retry vs. replay

**Retry** (`POST /workflows/{id}/retry`, `POST /tasks/{id}/retry`) continues a
*failed* run in place: failed tasks run again, the tasks they blocked follow,
completed tasks keep their results, and the run's status goes back to running.
Use it after a temporary problem. In Python: `client.retry_workflow(workflow_id)`,
`client.retry_task(task_id)`. **Replay** never touches the original - use it
after changing code, to debug, or to reproduce.

There is no replay command in the CLI; use the API, the client or the web UI.

## Storage

Plans and links live in Redis next to the run: `{shard:N}:workflow:replay:<new run>`
(what was reused, what changed) and `{shard:N}:workflow:replays:<original>` (its replays).
Attempts: `{shard:N}:task:attempts:<task id>`.

## Archived runs

Runs that moved to the archive (see [archive.md](archive.md)) can be read,
replayed and traced exactly like runs in Redis.
