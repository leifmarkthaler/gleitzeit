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
`completed_with_warnings`, `completed_with_failures`, `failed`, `cancelled`) can be replayed. A replay
starts from the definition as submitted (v0 of the [run history](run_history.md));
`version=N` starts from v0 plus the tasks added while the run ran (by an
agent or a person) up to version N, `version="head"` with all of them:

```python
r = await client.replay_workflow(workflow_id, version="head")
r["version"]          # the version it started from - also in its report
```

A replay from a version **replays the recorded structure** - the tasks an
agent added are part of it, even if the agent, run again, would add others;
to let it decide again, replay from a version before its additions. Map items
and loop iterations are not taken over: the replay computes them again (and
reuses unchanged ones). An added task that depends on a map item or on a task
of a later version cannot be part of a definition - such a replay is refused
(422), naming the tasks. **A replay runs again only
what receives a different input** - one changed prompt in a workflow with many
model calls runs that call and what its answer feeds, and keeps the original
answers everywhere else. Every task falls into one of three groups (the
replay's answer lists them):

| Group | Which tasks | What happens |
|---|---|---|
| `rerun` - scheduled to run | the task given as `from_task` and **everything after it**; changed and new tasks; tasks that did not complete in the original - a map or loop that completed with failed items (a tolerant join such as `all_done`) counts as not completed, also when the original is archived; validation tasks (routers, gates); tasks marked `replay: always`. Without `from_task` and without changes: everything (a plain replay) | runs (a validation may still skip it) |
| `check` - may run | downstream of a changed / new / validation / `replay: always` task (not below `from_task`) | when it is ready: **reused** if the original completed it with the same definition and the same recorded input, else it runs |
| `reused` - planned reuse | everything else | the original's result at once - if it and what it refers to (large values, files) can still be read; else it is checked, and runs |

"The same recorded input" is the task's parameters as its handler receives
them - references and the dependencies' results filled in - and the files it
reads, by content (`core/fingerprint.py`; the same as
[`gleitzeit diff`](diff.md) compares). The handler settings from gleitzeit.yaml
a task did not set itself count too - an Ollama task's `default_model` and
`default_options`, a vLLM task's `default_model`, an OpenAI-compatible task's
default endpoint, the Python mode and container image: a task that ran with
other ones is not reused, also when its reuse was planned (recorded since
0.5.8; runs recorded earlier are not compared on this). Only a genuine large
value reference (a `sha256:` digest under `$blob` with a `run` key) stands
for its content by its digest; any other mapping with a `$blob` key - a
task's result, a literal JSON schema that declares a property named `$blob`
- is data and is compared in full, so a change beside that key is a
different input. These are the input-fingerprint rules 3
(`gleitzeit-input-fingerprint/3`); earlier releases compared such a mapping by
its `$blob` key alone (see [input rules and earlier
records](evidence.md#input-rules-and-earlier-records)). A step recorded by an
earlier release whose input holds such a mapping, or a key such as `$$blob`,
has another fingerprint now: a replay does not reuse it, and
[required reuse](#required-reuse) refuses it. Ordinary inputs keep their
fingerprints. So:

- a validation that decides as before: what follows is reused (no model asked
  again); one that decides differently skips it, or the other branch runs;
- a corrected task with the same output: what follows is reused;
- a dependency's change in a field a task does not read (`${load.url}` when
  `load.n` changed) leaves it reused; a Python task receives whole results.
- an approval (a `signal/wait` task) holds only for what it was given: its
  dependencies' results are part of its input. When they differ - a corrected
  prompt wrote another text - the replay waits for the signal again; the old
  approval is never reused for content nobody saw ([signals](signals.md)).

Every task of a replay says why: `replay_decision` - `reused`,
`checked-reused`, or `checked-ran: input differs at inputs.load` (the first
difference), and `reused_from: <workflow>/<task>` when it took a result -
the run that **produced** it, also in a replay of a replay; `reused_via`
names the run it was taken from when that is another one.

**`replay: always`** on a task: it runs in every replay - for a step whose
output depends on something outside its recorded input (live data, the
time, a path opened in code); its dependents are checked by input. On a map
with a body it holds for every item's tasks (and loops inside an item).
**`from_task`** forces a task and everything after it to run - when the world
changed and the recorded input cannot show it. A plain replay (no change, no
`from_task`) runs everything, map items included - e.g. to measure how much
a model's answers vary. With `reuse_items=True` (`--reuse-items`) the map and
loop items of forced tasks are checked by their recorded input instead: the
maps run again, unchanged items are reused.

**Side effects.** Reusing a result does not repeat what the task did; running
it again does. A task that sent an email or wrote a database does it again
when it runs in a replay - read `rerun` and `check` before replaying such a
workflow.

**Inside a map or loop that runs again**, each instance - `fetch[3]`,
`critique#2` - is reused on its own by the same rule: a corrected `parse`
in a map of `fetch -> parse` runs every `parse[i]` again but no `fetch[i]`.
Not reused: validation tasks, and instances below `from_task` or in a plain
replay (unless `reuse_items`). An original in the archive is compared the same way - from its
archived manifest.

With a changed definition, the new run is marked `replay_definition_changed` and
the lineage lists the changed, added and removed tasks.

### Required reuse

What cannot be reused runs: a changed input, other handler defaults, a value or
file that cannot be read, an original that is gone - the task runs and calls
its model again. When that must not happen, name the tasks with
`require_reuse`: each one takes the original's result, or it is **refused** -
failed with the reason, before it can reach a handler. It never runs.

```python
await client.replay_workflow(run_id, workflow=changed, require_reuse=["choice_model#1", "setup"])
```

Over HTTP it is its own endpoint, `POST /workflows/{id}/replay/protected`
(the same body, `require_reuse` required); the ordinary `.../replay` refuses
the field (422). An older server has no such endpoint and creates nothing.

A name is a task of the definition (`setup`) or a concrete instance of a map
or loop body: `choice_model#1` (loop iterations count from 1), `fetch[0]`
(also of a map whose own task is the template: `gz.map(score, items)`),
`critique[0]#2`. The names are a plain list of distinct texts, taken as given. Protect the task that does the work you must not repeat - for
a decision (`gz.model_decision(..., name="choice")`) its model step,
`choice_model#k`. A later task that only reads its result (`choice#k`) is
refused only after the model has run.

**Refused at the request** (422, nothing submitted), each name with its reason:
a name that is no task or instance of the definition, a map or loop itself, a
task of a body without its instance, a validation or `replay: always` task, a
task this replay's plan runs (changed, new, under `from_task`, did not
complete in the original), an instance the original does not have or that did
not complete there, an instance of a map or loop that is reused whole, or one
under `from_task` or in a plain replay (unless `reuse_items`), and a task
reused at once whose result cannot be read now. Also: no DependencyWorker
running (503), or one that does not hold required reuse (409, listing it).

**Refused at dispatch**, when the replay reaches the task: whatever reason its
reuse fails - the first difference of its input, its handler defaults, its
files, a value not readable, the original gone meanwhile. Its record:
`status: failed`, `required_reuse: refused`, `replay_decision: refused: <reason>`.
The failure ends the run like any other (it is not retried; a resume of the
run decides again). A paused run leaves it pending until the resume.

**Fail closed.** The requirement is stored twice, in one transaction: the names
and their SHA-256 on the replay's plan, and a separate record with both. Every
dispatch of the run checks that all three agree. If one is missing, unreadable
or different, no task of that run is sent - each is refused with `the replay's
required reuse cannot be verified` - because the run can no longer tell which
tasks are protected. This assumes the run's Redis keys are not changed behind Gleitzeit's back: a
single missing or altered copy is caught, but if every record of the
requirement were removed, the run could not be told from an ordinary replay,
and if all three copies were rewritten consistently to other names, those
names would be protected instead. Use a Redis that does not
evict (`maxmemory-policy noeviction` - Gleitzeit's Redis health check warns
about any other policy).

**What it does not do.** It protects exactly the names given. Other tasks run
or are reused as in any replay: a routing task whose input changed runs (that
is no model call); a task after a branch point whose input did not change is
reused - required reuse does not make anything run. It does not check where a
run's starting state came from, nor link separate runs: it is a guarantee of
one replay against its original.

**What became of each name:** `GET /workflows/{id}/required-reuse`
(`client.get_required_reuse(id)`), live or archived - per name `reused` (with
`reused_from`, the run and task that produced it, and `reused_via`), `refused`
(with the reason), `skipped` / `blocked` / `cancelled` (the replay's control
flow), `not reached` (the run finished without it - e.g. a loop that stopped
earlier), `pending`, or `ran` (only a worker without the feature lets that
happen); `satisfied` when all were reused, and the run's counts. The lookup verifies the
stored requirement as a dispatch does, and that every task refused for required
reuse is among its names; if not - also when a record is of another Redis type,
or the separate record survives a plan that is gone - it answers 409 with the
problem and reports no outcome. 404 means the run is no replay with required
reuse, live or archived. In a replay
with required reuse every map or loop instance considered records its
`replay_decision`, so what ran is visible with its reason.

**Deployment.** The client asks the server first (`GET /system/features`
lists `replay.require_reuse`), then sends the replay to the protected endpoint
only - never to the ordinary one. A server without that endpoint (an older one,
also behind a newer process that answered the probe) creates nothing
(`required_reuse.Unsupported`); an answer that does not confirm the names is
reported as an error naming the new run. The API refuses the replay unless
every live DependencyWorker advertises the feature in its registry entry
(an entry without features, or with an unrecognised list, refuses it).

Supported deployment: every DependencyWorker holds the feature **from the
request until the protected replay has finished**. Upgrade or downgrade
workers between runs, not during one. A worker of an older version started
while the replay runs is not caught at the request; it would send protected
tasks like any other - the outcome shows `ran` and `satisfied: false`.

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

From the command line: `gleitzeit workflow replay <id> [--from-task T]
[--version N|head] [--workflow fixed.yaml] [--wait]` - it prints the version
and what is scheduled to run, what may run and what is reused. In the web UI:
Replay on a finished run's page, Replay from here on each version in its
History tab.

## Storage

Plans and links live in Redis next to the run: `{shard:N}:workflow:replay:<new run>`
(what was reused, what changed) and `{shard:N}:workflow:replays:<original>` (its replays).
Attempts: `{shard:N}:task:attempts:<task id>`.

## Archived runs

Runs that moved to the archive (see [archive.md](archive.md)) can be read,
replayed and traced exactly like runs in Redis.
