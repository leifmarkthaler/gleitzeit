# Design draft: control flow - join rules, map, loops, task cancel

Status: **draft** - not implemented. For discussion.

## Why

Gleitzeit runs a fixed DAG: every task runs once, when **all** its
dependencies completed; a failed task fails the run. That covers pipelines,
but not several patterns agent workflows need: "continue when 3 of 5 agents
answered", "one agent per document found", "revise until the judge
approves". Measured against the standard catalogue - *Workflow Control-Flow
Patterns: A Revised View* (Russell, ter Hofstede, van der Aalst, Mulyar,
BPM Center Report BPM-06-22, 2006; 43 patterns, WCP-1 to WCP-43) - Gleitzeit
0.0.9 supports 9, partly 4, not 30:

| Group | + supported | ± partly | – not |
|---|---|---|---|
| Basic | 1 Sequence, 2 Parallel Split, 3 Synchronization | 4 Exclusive Choice (one validation per branch) | 5 Simple Merge |
| Branching, joins | | 6 Multi-Choice | 7, 8, 9 Discriminator, 28-29, 30-32 Partial Join, 33, 37-38 Synchronizing Merge, 41-42 |
| Multiple instances | 12, 13 (count in the definition) | 14 (count known at submission - Python builder) | 15, 26, 27, 34-36 |
| State-based | | 16 Deferred Choice (`signal/wait_any` says which signal) | 17, 18 Milestone, 39 Critical Section, 40 |
| Cancellation | 20 Cancel Case | | 19 Cancel Activity, 25 |
| Iteration | | | 10 Arbitrary Cycles, 21 Structured Loop, 22 Recursion |
| Termination, triggers | 11 Implicit Termination, 23 Transient Trigger, 24 Persistent Trigger | | 43 Explicit Termination |

Checked with runs, not only from the code: after an exclusive choice
(validation tasks with `on_failure: skip`), a task depending on both branches
is always skipped - a skipped dependency skips its dependents
(`docs/handlers/validation_behavior.md`). In the five-agent experiment one
failed agent blocked the tally of the other four.

For a DAG engine the score is normal (the catalogue targets BPM systems).
Four features close the gaps that matter for Gleitzeit's use:

| Feature | Patterns | Agent use |
|---|---|---|
| 1. Join rules | 5, 7, 9, 28-32, 34, 35, 37 | quorum of agents; merge after a choice; first answer wins |
| 2. Map (dynamic fan-out) | 12-15, 27, 36 | one agent per item of an upstream result |
| 3. Loops with a limit | 21 (10 no: only structured loops) | revise until approved, at most N times |
| 4. Cancel a task | 19 (25 with several) | stop one slow agent, keep the run |

Not proposed: arbitrary cycles (10), recursion (22), critical sections and
interleaving (17, 39, 40), milestones (18), thread split/merge (41, 42),
explicit termination (43). Rare in practice, costly in an event-driven engine.

## 1. Join rules

A task says when it may run, based on the outcome of its dependencies:

```yaml
- id: tally
  depends_on: [agent_0, agent_1, agent_2, agent_3, agent_4]
  join: {min_succeeded: 3}          # quorum

- id: invoice                       # merge after an exclusive choice
  depends_on: [ship_express, ship_standard]
  join: any_succeeded

- id: report
  depends_on: [a, b, c]
  join: all_done                    # whatever happened to them
```

| `join` | runs when | if it can never be met |
|---|---|---|
| `all_succeeded` (default, today) | every dependency completed | skipped if one was skipped, blocked if one failed (today) |
| `{min_succeeded: N}` | N dependencies completed | blocked - fewer than N can still complete |
| `any_succeeded` | at least one completed, all others finished | skipped - none completed |
| `first_succeeded` | the first one completed (does not wait for the rest) | skipped |
| `all_done` | every dependency finished in any way | - |

Optional `cancel_remaining: true` with `min_succeeded` / `first_succeeded`:
dependencies still running when the join fires are cancelled (patterns 29,
32, 35) - only with feature 4.

**Inputs:** `inputs` contains the dependencies that completed; the others
are missing, and `inputs["_join"]` lists `{succeeded, failed, skipped,
cancelled}` task ids, so the task knows what it got. A `${dep.field}`
reference to a dependency that did not complete fails the task as today
(use `inputs` for optional dependencies) - see "Where it might break".

**Run status:** a failed task no longer fails the run by itself if a join
tolerates it. The run is:

- `failed` - a task failed and nothing tolerated it (something was blocked
  by it, or it has no dependents and is not tolerated - see below);
- `completed_with_failures` - every task finished, some failed, all
  failures were absorbed by joins;
- `completed_with_skips`, `completed` - as today.

A failed task with **no** dependents fails the run as today, unless marked
`optional: true` (e.g. a best-effort notification).

**Retries are unchanged:** a failing agent is retried as configured; only
its final failure counts for the join.

## 2. Map: one task per item

```yaml
- id: find_documents
  type: python
  params:
    code: |
      import pathlib
      result = sorted(str(p) for p in pathlib.Path("docs").glob("*.md"))

- id: summarise
  depends_on: [find_documents]
  map: ${find_documents}             # a list from an upstream result
  max_items: 50                      # required: a run must stay bounded
  type: shell
  params:
    command: claude
    args: [-p, "Summarise ${item}", --tools, ""]

- id: index
  depends_on: [summarise]            # waits for all instances (join rules apply)
```

- When `find_documents` completes, the task `summarise` becomes N instances
  `summarise[0]` ... `summarise[N-1]`; `${item}` / `${item_index}` are the
  element and its position.
- The result of `summarise` (for `${summarise}`, `inputs["summarise"]`) is the
  list of instance results in item order; with a join rule that tolerates
  failures, failed instances are `null`.
- `max_items` is required (more items fail the task), so an upstream result
  cannot create millions of tasks.
- Python builder: `summarise = shell.map(docs.lines, lambda item: ...)` or
  similar - to be designed.

## 3. Loops with a limit

```yaml
- id: draft
  ...
- id: revise_until_approved
  loop:
    tasks: [critique, revise]        # a group of tasks, run in order, repeated
    until: ${critique.approved} == true
    max_iterations: 3                # required
```

- A loop is a **group** of tasks in the graph, entered once and left once
  (structured loop, pattern 21); the graph outside stays a DAG.
- Each iteration's tasks are new task instances (`critique#1`, `critique#2`),
  each with its own attempts, result and input - auditable and replayable
  like any task. `${critique}` after the loop is the last iteration.
- `until` is evaluated with the validation expressions (same syntax).
- Hitting `max_iterations` is not an error by default (`on_limit: fail`
  makes it one).

## 4. Cancel a task

`POST /tasks/{id}/cancel` (and the UI button) cancel that task: it stops if
running (as on a timeout), its status is `cancelled`, and its dependents are
treated like after a failure - blocked, unless a join rule tolerates it. The
run is not cancelled (today any task cancel cancels the run).
`POST /workflows/{id}/cancel` stays as it is.

## Where it might break Gleitzeit

From a read of the code (DependencyWorker, resolution, replay, archive,
reconciliation, API, client, UI) and runs against a live instance. Line numbers
refer to 0.0.9 and are given to find the places, not as a fixed plan.

### Existing bugs found on the way (task cancel, verified with runs) - fixed

Fixed after this analysis (see CHANGELOG, Unreleased): a task cancel now cancels
its run as the hard-fail policy intends, running tasks are stopped, late
results and signal timeouts no longer overwrite `cancelled`, undispatched
tasks are listed and cancellable, cancelling a run keeps `skipped` tasks.
What they showed still matters for feature 4:


1. **Cancelling a running task is silently ignored.** `POST /tasks/{id}/cancel`
   answers `cancelled`, but the task finishes, overwrites its status with
   `completed` (`task_execution_worker.py` ~542, no check), its dependents
   run, and the run ends `completed`. Nothing interrupts a running handler.
2. **Cancelling a waiting task hangs the run.** The endpoint sets the status
   to `cancelled` *before* emitting `task:cancelled`; the DependencyWorker's
   `handle_task_cancellation` sees "already cancelled" and returns
   (~1351). Dependents are never resolved; `check_workflow_completion` does
   not count cancelled tasks (~986). Seen: a run stuck in `waiting` with its
   task `cancelled`.
3. A task that is not dispatched yet has no id in the task list - it cannot
   be cancelled at all.

Reported by the analysis and not yet verified: the reconciliation worker's `mark_workflow_completed`
always writes `completed`, never `completed_with_skips` (~805); the
`WorkflowStatus` enum has no `completed_with_skips`; UI status filters and
badges lacked `completed_with_skips` and `cancelled` (fixed).

### Cross-cutting: the places every feature touches

- **Readiness is checked in three places** - initial dispatch (and replay),
  after a completion (`find_ready_tasks`), resume - each with
  "all dependencies in `tasks:completed`". All three need the same rule
  (one function, not three copies).
- **Readiness is only re-checked when a dependency *completes*.** A
  dependency that ends skipped, failed, blocked or cancelled never triggers
  a check of its dependents. For join rules this is the central change: every
  terminal outcome of a task must re-evaluate its dependents - otherwise an
  `all_done` or quorum join whose last dependency failed waits forever.
- **The loader drops unknown task fields.** `transform_task` builds a fixed
  dict; `join`, `map`, `loop` must be added there (and pass validation),
  or they silently do nothing.
- **Final statuses are listed in many places**: `TERMINAL_WORKFLOW_STATUSES`,
  `archive.TERMINAL`, `replay.FINISHED`, the client's waits, `Run.ok`, the UI
  templates (detail pages, filters, badges), reconciliation's Lua status
  lists. A new status (`completed_with_failures`) must be added everywhere -
  the `completed_with_skips` timeout bug (fixed in 4e0244d4c) is what
  happens when one is missed. Better: one list in the code, imported
  everywhere; the API exposes it for the UI.
- **The reconciliation worker re-enforces the old rules**: it fails any
  running run with `failed_tasks > 0` (~488, ~556), treats
  `completed < total` without active tasks as a zombie, sums counters without
  `scheduled` and `cancelled`. It must use the same completion logic as the
  DependencyWorker - otherwise it "repairs" correct runs into failed ones.

### 1. Join rules

- **Skip propagation skips the whole downstream cone** (`_resolve_without_running`,
  a BFS over all descendants). It must stop at a task whose join can still be
  met, and evaluate the join instead.
- **Hard fail**: `handle_task_failure` blocks every unstarted task and fails the
  run immediately; `check_workflow_completion` fails a run with any failed or
  blocked task. Both must ask "was this failure absorbed by a join?".
- **Counters**: `failed_tasks > 0` currently means "the run failed". A run
  `completed_with_failures` has failed tasks - the meaning changes; the
  reconciliation and event monitor (`event_monitor.py` ~242) rely on it.
- **References to optional dependencies**: `${dep.x}` to a skipped or failed
  dependency fails the task (correct, but surprising); the loader's check
  "is an ancestor" passes. Validation should warn when a task under a
  tolerant join references a dependency by `${}` (use `inputs`).
- **Idempotency**: `handle_task_failure` increments `failed_tasks` without a
  guard (completion has one). With joins depending on exact counts, a
  redelivered failure message would be counted twice - needs the same
  set-based guard as completion.
- **Resume** unblocks tasks blocked by failed ones and recomputes doomed
  descendants; with joins, "blocked" must be re-derived from the join rules.
- **Replay** plans "what re-runs" from completed keys; a task that ran under a
  join with some failed inputs - should a replay re-run the failed ones? (yes
  by default: that is the point of a replay).

### 2. Map

- **The graph and `total_tasks` are fixed at submission**: `dependency:graph`
  hash, `total_tasks` / `pending_tasks` counters, `MAX_TASKS_PER_WORKFLOW`.
  Completion is `accounted >= total` - a run could finish before the instances
  exist, or never if they are not counted. Expansion must add the instances
  to the graph and raise `total_tasks` atomically, before any of them runs.
- **Everything iterates the definition's tasks**: task lists in the API, the
  task->workflow index (written only by the loader - instances would be 404
  in the API), lost-task detection, counts, run index, archive manifest and
  deletion (`run_keys`, `delete_run`), replay. Instances must be recorded
  where definition tasks are (a per-run "tasks" set that all of these read).
- **Names and results**: the client and `Run` key tasks by name - instances
  would overwrite each other; `${summarise}` must mean the list of instance
  results (an aggregate, written when the last instance resolves).
- **Replay** needs instance-level reuse (re-run only the failed instances).

### 3. Loops

The deepest change - "each task runs at most once per run" is assumed in:

- the dedup sets `tasks:running` / `tasks:completed` (a second iteration is
  dropped as a redelivery);
- one state hash and one attempts list per task id; `task_record.get_input`
  reconstructs an attempt's input from *current* upstream results - with
  loops, upstream results change, so earlier iterations' inputs could no
  longer be reconstructed (its docstring states the assumption);
- `${ref}` always reads the latest result; the loader rejects cycles and
  self-references.

So iterations must be **separate task instances** (`critique#1`,
`critique#2`), not re-runs of one task - which reuses the instance mechanism of
map. That is why map comes before loops.

### 4. Task cancel

- Fix the two bugs above first (ordering in the endpoint; the guard in
  `handle_task_cancellation`).
- Stopping a running task: the TaskExecutionWorker must notice the cancel
  (a per-task cancel key it checks, or a command like worker stop) and kill
  the handler's process (shell and python handlers already kill on timeout;
  ollama/http requests can be cancelled as asyncio tasks).
- A completion arriving after a cancel must not overwrite `cancelled`.
- Today a cancel cascades to dependents and cancels the run (~1391-1422) -
  remove both; dependents are resolved by the join rule (blocked by default).
- `cancelled` must count towards completion, and pending (not yet
  dispatched) tasks must be cancellable by their definition key.

### What does not break

- Results, blobs, the archive format for completed runs, signals, timers,
  retries of a single task, validation tasks with the default join: the
  default join rule is today's behaviour, so existing workflows behave the
  same.
- Lost-task detection works per execution id - fine for instances and
  iterations once they are in the per-run task set.

## Order

0. **Groundwork** (no new features, makes the rest safe): one function for
   "is this task ready" used by all three dispatch paths; re-check dependents
   on *every* terminal outcome; one list of final statuses used everywhere;
   reconciliation using the DependencyWorker's completion logic; an
   idempotency guard for failures; a per-run set of all task ids that the API,
   archive and reconciliation read. Fix the task-cancel bugs.
1. **Join rules** - the core change; quorum and merges are what agents need.
2. **Task cancel** - small once joins define what a cancelled dependency means.
3. **Map** - task instances added at runtime.
4. **Loops** - reuse instances (iterations are instances).

Each step keeps existing workflows working unchanged (the default join is
today's rule); the test suite plus new end-to-end tests per pattern (the WCP
numbers above) show it.
