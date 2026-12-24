# Design record: control flow - join rules, a versioned run graph, task cancel

Status: **implemented** - join rules, task cancel, the run graph (commits,
history, backup, adding tasks), map, loops, map bodies, nesting and the Python
API are built. This page is kept as the design record; the "Differences" and
"Implemented" notes say where the code differs from the text. Built since:
the diff between runs ([diff](../features/diff.md)) and replay from a version
(`version=N`, [replay](../features/replay.md)). Not built: result reuse by
execution key, definition refs and tags, `run.add(...)` in the Python API, join
rules on a loop.
User documentation: [join rules](../patterns/join_rules.md),
[map](../patterns/map.md), [loop](../patterns/loop.md),
[run history](../features/run_history.md), [Python API](../PYTHON_API.md).

## Why

Gleitzeit runs a fixed DAG: every task runs once, when **all** its
dependencies completed; a failed task fails the run. That covers pipelines,
but not several patterns agent workflows need: "continue when 3 of 5 agents
answered", "one agent per document found", "revise until the judge
approves", "a planner adds the next steps". Measured against the standard
catalogue - *Workflow Control-Flow Patterns: A Revised View* (Russell,
ter Hofstede, van der Aalst, Mulyar, BPM Center Report BPM-06-22, 2006; 43
patterns, WCP-1 to WCP-43) - Gleitzeit 0.0.9 supports 9, partly 4, not 30:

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
is always skipped - a skipped dependency skips its dependents. In the
five-agent experiment one failed agent blocked the tally of the other four.

For a DAG engine the score is normal (the catalogue targets BPM systems).
Three pieces close the gaps that matter for Gleitzeit's use:

| Piece | Patterns | Agent use |
|---|---|---|
| 1. Join rules - *when* a task runs | 5, 7, 9, 28-32, 34, 35, 37 | quorum of agents; merge after a choice; first answer wins |
| 2. A versioned run graph - tasks *added* while a run runs | | |
|   2a. map | 12-15, 27, 36 | one agent per item of an upstream result |
|   2b. loops with a limit | 21 | revise until approved, at most N times |
|   2c. adding tasks | (beyond the catalogue) | a planner agent adds the next steps; auditable |
| 3. Cancel a task | 19 (25 with several) | stop one slow agent, keep the run |

Not proposed: arbitrary cycles (10), recursion (22), critical sections and
interleaving (17, 39, 40), milestones (18), thread split/merge (41, 42),
explicit termination (43). Rare in practice, costly in an event-driven engine.

## 1. Join rules

> **Implemented** - user documentation: [docs/patterns/join_rules.md](../patterns/join_rules.md).
> Differences from this draft: a join that can never be met is *blocked* if a
> dependency failed, else *cancelled* if one was cancelled, else *skipped* (for
> every rule); `first_succeeded` does not wait for the rest either
> (`{min_succeeded: 1}`); `inputs["_join"]` groups the dependencies by status
> with their author names; absorbed cancels end the run `completed_with_skips`.

A task says when it may run, based on the outcome of its dependencies:

```yaml
- name: tally
  depends_on: [agent_0, agent_1, agent_2, agent_3, agent_4]
  join: {min_succeeded: 3}          # quorum

- name: invoice                       # merge after an exclusive choice
  depends_on: [ship_express, ship_standard]
  join: any_succeeded

- name: report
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
32, 35) - with piece 3.

**Inputs:** `inputs` contains the dependencies that completed; the others
are missing, and `inputs["_join"]` lists `{succeeded, failed, skipped,
cancelled}` task ids, so the task knows what it got. A `${dep.field}`
reference to a dependency that did not complete fails the task as today
(use `inputs` for optional dependencies).

**Run status:** a failed task no longer fails the run by itself if a join
tolerates it. The run is:

- `failed` - a task failed and nothing tolerated it;
- `completed_with_failures` - every task finished, some failed, all
  failures were absorbed by joins;
- `completed_with_skips`, `completed` - as today.

A failed task with **no** dependents fails the run as today, unless marked
`optional: true` (e.g. a best-effort notification). Retries are unchanged: a
failing agent is retried as configured; only its final failure counts.

## 2. A versioned run graph

> **Implemented: commits, history, backup, adding tasks (2c)** - user
> documentation: [docs/features/run_history.md](../features/run_history.md).
> As designed, with these details: tasks keep internal UUIDs plus the
> author's key (node ids like `summarise[3]` come with map); added tasks carry
> `origin: added`; the definition object leaves out the run id; the
> DependencyWorker finishes a run only if `total_tasks` is unchanged (atomic,
> so adding and finishing exclude each other). Map (2a) and loops (2b) were
> built later. Not yet: `run.add` in the Python API (adding to a running run
> is `client.add_tasks` / `POST /workflows/{id}/tasks`), replay from a
> version, definition refs/tags.

### The idea

A run's graph is versioned like a git history, append-only:

- **v0 is the definition as submitted** - immutable, content-addressed (as
  the archive stores manifests and blobs).
- **Every change while the run runs is a commit on top** - a map expanding,
  a loop iteration starting, a task added by an agent or a person. A commit
  only **adds nodes**; it never changes or removes one. It records its
  parent version, the nodes, and its **cause**.
- **The run's graph = v0 + all commits** (its HEAD).

```
v0  definition: find_documents, summarise (map), index
v1  + summarise[0..4]          cause: find_documents completed, 5 items
v2  + critique#2, revise#2     cause: loop "improve", critique#1.approved = false
v3  + notify                   cause: added by "planner" (POST /workflows/{id}/tasks)
```

### Why not change the graph in place

The analysis below shows that "the graph is fixed" and "every task runs at
most once" are assumed all over the code - dedup sets, one result and one
attempt list per task, input reconstruction ("results of completed tasks
never change"), replay, the archive. Changing the graph in place breaks all of
them. Appending nodes **keeps every one of these assumptions true**:

- A loop iteration is not a re-run of `critique` - it is a new node
  `critique#2`. Every node still runs once, has one result that never
  changes; an attempt's input stays reconstructable.
- "The graph is fixed" becomes "**each version** is fixed": a reader asks for
  the graph at HEAD (or at a version) instead of the definition.
- Auditing gets better: the history says when which tasks appeared, and why.

### Organisation: layers, objects, refs

Modelled on git's object model - immutable content-addressed objects plus a
few mutable pointers - but not using git itself (a repository per run would
be far too slow and coarse; the model is what is worth taking).

**Three layers, kept apart:**

```
 definitions (like a repo)      runs (like branches)            execution (like CI results)
 ─────────────────────────      ─────────────────────           ───────────────────────────
 brainstorm  d1 ── d2 ── d3     run A:  d2 ─ c1 ─ c2  (HEAD)    per node: status, attempts,
   ref "brainstorm" → d3        run B:  d3 ─ c1'                result → blob (immutable)
   tag "prod" → d2              replay of A:  A@c1 ─ c1'' ...
```

1. **Definitions** - a submitted workflow is an object; the same definition
   submitted twice is the same object ("which runs used exactly this?").
   Later: a ref per workflow name, so edits to a workflow have a history, and
   tags (`prod`). *Optional, a later step.*
2. **Runs** - a run is a branch whose root is its definition object; every
   runtime change (map, loop, added task) is a commit on top; the run's ref
   points to its HEAD. A replay is a new branch from a commit of the original
   (v0 or vN).
3. **Execution** - status, attempts and results per node: attached to node
   ids, **not part of any hash** (like CI results attached to a git commit).
   Status changes (pending → running → completed) are mutable; a completed
   result is immutable (a blob).

The core decision: **commits describe what should run; execution records what
happened.** If statuses were part of commits, every status change would be a
commit - noise, and a conflict between workers.

**Objects** - immutable, addressed by the sha256 of their canonical JSON
(sorted keys, no whitespace):

| Object | Contents | git |
|---|---|---|
| blob | a value: a result, a large input (exists today) | blob |
| node | task spec: id, type, method, params, dependencies (node ids), join, `origin` (`definition` / `map` / `loop` / `added`), `template` (e.g. `summarise`) | tree entry |
| commit | parent commit, node objects added, cause (`{kind, by_task or author, detail}`), time | commit |
| definition | the workflow as submitted (normalised) | the root commit of a run |

**Node ids** come from the template and position: `summarise[3]` (map item
3), `critique#2` (loop iteration 2); added nodes keep their own `name` (unique in
the run, without `[` or `#`).

**Refs** - the only mutable things besides execution state:

- `runs/<run id>` → the run's HEAD commit; moved only by `commit_nodes()`
  (compare-and-swap);
- later: `workflows/<name>` → a definition, and tags.

**Storage** (the decision and its reasons: *Persistence* below):

- *Primary, in Redis:* per run the commit objects and the commit list
  (`{shard:N}:workflow:graph:objects:<run>` and
  `{shard:N}:workflow:graph:commits:<run>`; the node index
  `{shard:N}:workflow:graph:nodes:<run>`), HEAD in the run state (`graph_head`,
  `graph_version`); plus a
  **materialised index** of the graph at HEAD - the dependency graph and the
  per-run task index (today written once by the loader), extended by each
  commit. Like git's index it is derived: rebuildable from the commits at any
  time (reconciliation can check it).
- *Backup and archive (filesystem / S3):* `objects/sha256/<ab>/<rest>` for
  nodes, commits and definitions, next to today's `blobs/`;
  `refs/runs/<run id>`. Written shortly after each commit (outbox), and at
  archive time for the rest of the run. The existing mark-and-sweep GC extends
  naturally: everything reachable from a ref (and the manifests) stays.

### Persistence: Redis first, commits backed up to S3

**Decision.** Redis is the primary store for commits, refs, the graph index
and execution state - as for everything live today. Every commit is copied to
the archive store (filesystem or S3) shortly after, through an outbox.

**Why Redis first:**

- **One system, one transaction.** The commit, the graph index, the task
  index and the counters change in one atomic Redis transaction (a Lua
  script, which also does the compare-and-swap on HEAD). No ordering problem
  between two systems, no "written to one, crashed before the other".
- **It is the existing rule:** Redis holds what is live, the archive what is
  finished. Commits follow it - no new principle.
- **No new runtime dependency:** a slow or unavailable S3 delays the backup,
  never a run.
- **Durability beyond Redis buys little for the plan alone:** a run's
  execution state (completed tasks, results, attempts) is in Redis anyway; a
  plan without it cannot continue a run. What matters is that Redis itself is
  durable (below).

**The outbox** - so that the backup cannot silently miss a commit:

1. The commit transaction also appends an entry to a backup stream
   (`{shard:N}:objects:outbox`) - in the same transaction, so a commit
   cannot exist without its backup entry.
2. The ArchiveWorker reads the stream (consumer group), writes the objects
   and the run's ref to the archive store, and acknowledges only after the
   write succeeded. At-least-once; objects are content-addressed, so a repeated
   write is harmless (same key, same content).
3. **Lag is visible:** commits not yet backed up, and the age of the oldest,
   are a metric (`/system/metrics`, UI); a stuck backup is noticed.
4. **Tamper evidence:** the backed-up ref carries the chain head (the latest
   commit hash) - an external copy of the hash chain, seconds after the
   commit. With S3 Object Lock it cannot be altered even with the store's
   credentials. Verifying a run = recomputing its chain and comparing with the
   external head.

**Redis persistence becomes the durability guarantee.** The Docker setup runs
Redis with `appendonly yes`; a native install depends on the user's Redis
configuration. `gleitzeit serve` checks at start (`CONFIG GET appendonly` /
`save`) and warns clearly if Redis persists nothing - worth doing on its own,
since all live state depends on it today.

**Rejected alternative: S3 as the source of truth** (objects and refs in S3,
Redis only a cache). It would keep the plan even if Redis were lost, and is
attractive for several machines. Rejected for now:

- Two systems per commit: S3 first, then Redis - a crash in between needs
  repair by reconciliation (the class of bugs this design avoids).
- Refs need conditional writes (`If-None-Match: *`, create-only ref versions
  `refs/runs/<run>/v0003`): supported by AWS S3 (since 2024), not verified for
  RustFS, our Docker archive.
- S3 latency on every commit, and S3 as a runtime dependency.
- The benefit is small while execution state stays in Redis (above).

**Revisit when** runs span several data centres, or very long runs make Redis
memory the limit. The content-addressed format allows moving objects to S3 as
primary later without changing the data model.

**What falls out of it:**

- **Result reuse like a build cache.** A node's *execution key* is the hash
  of its node object plus the hashes of its resolved inputs. Equal key →
  equal result: a replay reuses every result whose node *and* inputs are
  unchanged - automatically, instead of today's rules - and only what
  actually changed runs again (an LLM finding 6 documents instead of 5
  re-runs only what depends on that). Opt-out per task for non-deterministic
  steps that must run again (`cache: false`).
- **Diff between runs or versions:** nodes added/changed, and per node the
  inputs and results side by side - "what changed between the original and
  the replay".
- **Integrity:** an archived run can be verified - its commits form a hash
  chain from the definition; nothing can be changed afterwards unnoticed.

**Not taken from git:** merges (runs do not merge - there is no meaningful
merge of two executions), rewriting history (rebase, amend: append-only is the
point), git as storage.

### Committing

One operation, `commit_nodes(run, parent, nodes, cause)`, used by map, loops
and the API:

1. **Validated** like a definition: known task types and parameters,
   references only to existing nodes, unique ids, limits.
2. **Atomic and conflict-safe** (a Lua script or a Redis transaction, like
   git updating a ref): only if HEAD is still `parent` - otherwise re-read
   and retry. Two expansions at the same time cannot lose one.
3. In the same step: append the commit, add the nodes to the dependency
   graph and the per-run task index, raise `total_tasks` / `pending_tasks`,
   and add the backup entry to the outbox (see *Persistence*).
   The new nodes exist and are counted **before** any of them can run.
4. Then the new nodes are dispatched like any task whose dependencies are
   met.

Cycles are impossible by construction: a commit only adds nodes, and their
dependencies already exist.

**Collectors.** A node in v0 cannot get new dependencies later (append-only).
So the node that stands for "all of them" - the map's result, the loop's
result - is a **collector**: its dependencies are defined by membership
("every node made from template `summarise`"), resolved at HEAD, plus the
condition that the expansion has happened. A collector does no work; it
completes with the aggregate result (map: the list of instance results;
loop: the last iteration's result) and its join rule applies (e.g. a map
with `join: {min_succeeded: 3}`).

### 2a. Map: one task per item

> **Implemented** - user documentation: [docs/patterns/map.md](../patterns/map.md).
> Details: `map` may also be a literal list; the collector has status
> `mapping` while its instances run; instances get the collector's
> dependencies (so their `inputs` are the same), not its join; the expansion
> commit also rewrites the collector's dependency-index entry (derived data);
> `max_items` is optional (default 100, at most 1000); a run holds at most
> `GLEITZEIT_MAX_TASKS_PER_WORKFLOW` tasks (default 10000).

```yaml
- name: find_documents
  type: python
  params:
    code: |
      import pathlib
      result = sorted(str(p) for p in pathlib.Path("docs").glob("*.md"))

- name: summarise                      # in v0: the template and its collector
  depends_on: [find_documents]
  map: ${find_documents}             # a list from an upstream result
  max_items: 50                      # optional (default 100): a run must stay bounded
  type: shell
  params:
    command: claude
    args: [-p, "Summarise ${item}", --tools, ""]

- name: index
  depends_on: [summarise]            # the collector: waits for the instances
```

- When `find_documents` completes, the DependencyWorker commits
  `summarise[0]` ... `summarise[N-1]` (cause: `find_documents`, N items);
  `${item}` / `${item_index}` are the element and its position.
- `${summarise}` / `inputs["summarise"]` is the collector's result: the
  instance results in item order (`null` for failed ones if the join
  tolerates failures).
- More than `max_items` items fail the map; zero items complete the
  collector with `[]`.

### 2b. Loops with a limit

> **Implemented** - user documentation: [docs/patterns/loop.md](../patterns/loop.md).
> Differences from this draft: iteration 1 is committed when the loop's
> dependencies are met (like a map), not part of v0; `until` is an
> expression over the iteration's results (`critique.approved == True`, as
> in validation tasks); `${previous}` (with an optional `start`) and
> `${iteration}`; the body has exactly one final task, whose result is the
> iteration's; `on_limit: complete | fail`. Loops and maps inside a loop were built
> later (nesting, 2d). Not yet: join rules on a loop (`join`, `map` and
> `cancel_remaining` on a loop task are rejected).

```yaml
- name: improve
  depends_on: [draft]
  loop:
    tasks:                            # the body, one iteration
      - name: critique
        ...
      - name: revise
        depends_on: [critique]
        ...
    until: ${critique.approved} == true
    max_iterations: 3                 # required
```

- v0 contains iteration 1 (`critique#1`, `revise#1`) and the collector
  `improve`.
- When an iteration's last node completes, `until` is evaluated (validation
  expressions); if false and below the limit, a commit adds the next
  iteration (`critique#2` depending on `revise#1`, ...). Otherwise the
  collector completes with the last iteration's result.
- Hitting `max_iterations` is not an error by default (`on_limit: fail`).
- A structured loop (pattern 21): entered once, left once; outside, the
  graph stays a DAG.

### 2d. Several tasks per item, and nesting

> **Status: built** (steps 1-6: one rewrite function, `scope` and triggers,
> map bodies, failures inside items, nesting up to 3 levels:
> `scopes.instance`, the Python API: `gz.map` over several tasks).

**What it is for:** "for every question: research, then write up" - and
combinations: a review loop for every document (loop in a map), a fan-out in
every iteration (map in a loop).

```yaml
- name: per_question
  depends_on: [decompose]
  map: ${decompose}
  tasks:                           # the body: a small graph, run once per item
    - name: research
      type: shell
      params: {command: claude, args: [-p, "Research ${item}"]}
    - name: write
      depends_on: [research]
      type: shell
      params: {command: claude, args: [-p, "Write up ${research.stdout}"]}
```

```python
def per_question(question):
    notes = research(question)
    return write(notes)                     # the item's result: the body's last task

answers = gz.map(per_question, decompose(topic))
```

#### Semantics

- **The body is a graph like a loop body:** its tasks, their dependencies
  among each other and on tasks the map depends on, exactly **one final task**
  (no other body task depends on it). The item's result is the final task's
  result; the map's result is the list of the items' results, in order.
- **Expansion:** when the map's dependencies are met, *all* items' bodies are
  committed at once (one commit, cause `map`, N x body size nodes). Within an
  item `${research}` is that item's `research`; `${item}` / `${item_index}` as
  today.
- **Instance names: the body name plus the item's index** - `research[0]`,
  `write[0]`, `research[1]` ... (not `per_question[0].research`: a dot
  separates fields in `${task.field}`). Body names are local to the body but
  unique in the run - as for loops.
- **The map waits for the items' final tasks** (membership: the nodes made
  from it that are an item's final task). Its join rule applies per item: an
  item counts as completed if its final task completed, else as failed /
  skipped / cancelled like its final task.
- **Failures inside an item:** with a tolerant join (`all_done`, quorum,
  `first_succeeded`) a failure in an item is contained in the item: the
  failure and everything it blocks *in that item* are absorbed, the item's
  result is `None`, the run continues (`completed_with_failures`). Without, a
  failure fails the run as today.
- **cancel_remaining** cancels every open task of the remaining items.
- **The one-task form stays:** a map task with its own `type`/`params` is a
  body of one task, named `<map>[i]` as today.

#### Nesting

A body (of a map or a loop) may contain maps and loops; their bodies are
expanded when they run, each as its own commit.

- **Names compose from the outside in:** a loop in a map item:
  `critique[0]#2` (item 0, iteration 2); a map in a loop iteration:
  `research#2[0]`. Each level rewrites the names of its own body - also inside
  nested bodies - and leaves the rest.
- **`${item}` is the innermost map's element**, `${previous}` / `${iteration}`
  the innermost loop's. An outer element is passed in explicitly (e.g. as
  part of the inner map's items, or through a task's parameters).
- **Depth:** at most 3 levels of nesting; every expansion counts against the
  run's task limit (`MAX_TASKS_PER_WORKFLOW`, 10 000) - an expansion that would
  exceed it fails its map / loop task with a clear error, it is not committed.

#### The audit trail: one run, one history

Items and nested levels are **nodes of the same run** - no child runs. Every
expansion is a commit in the run's history; the whole run, with every item
and iteration, is one hash chain - verified and backed up as one.

- **Each node records where it belongs - explicitly, not only in its name:**
  a `scope` field, outermost first:

  ```json
  {"name": "critique[3]#2", "origin": "loop", "template": "<critique_loop[3] id>",
   "scope": [{"kind": "map", "task": "per_question", "item_index": 3},
             {"kind": "loop", "task": "critique_loop", "iteration": 2}]}
  ```

  It is part of the node's content (and so of its address and the chain):
  the hierarchy does not depend on a naming convention, and the UI groups by
  it. One-task maps and loops record it too (one level).
- **Each commit's cause names its trigger,** also for nested expansions:
  `{"kind": "loop", "task": "critique_loop[3]", "iteration": 2, "scope": [...],
  "after": "<the node whose completion triggered it>"}` - "why does this node
  exist" is answered by the history alone.
- **Execution stays per node:** attempts, reconstructable inputs, results; a
  failure absorbed inside an item stays visible as `failed` with its error
  (the run: `completed_with_failures`).
- **What each item ran with is in its nodes:** the element is put into the
  parameters when the nodes are made.

Not chosen: a child run per item or sub-graph (as in other engines) - the
trail would be split over many runs with their own histories, linked only by
reference, each verified separately.

#### What it takes - and where it might break

| Place | Today | With bodies |
|---|---|---|
| Instances of a map (`run_graph.instances`) | every node made from it | the items' **final** nodes (marked `item_final`) |
| Run status (`run_progress.final_status`) | every `blocked` task fails the run | blocked tasks inside an absorbed item are absorbed too (`tasks:absorbed` covers them) |
| Absorption (`_absorbed`) | a failure is absorbed if all its dependents tolerate it | ... or if it is inside a map item and the map tolerates failures |
| Name / reference rewriting | `mapping.substitute` (item) and `loops.rewrite` (previous, iteration, local names), separately | one function for both (`core/scopes.py`), aware of nested bodies (an outer level must not replace an inner map's `${item}`) |
| Loop body validation | refuses maps and loops | allows them up to the depth limit |
| Validation of a map body | - | as a loop body: item 0 validated as the graph it will be |
| Replay (`replay.submittable`) | converts loop bodies | map bodies too, recursively |
| Python API | `gz.map` requires one task | a function adding several tasks becomes the body |
| Scaling | measured for one task per item | N x body size nodes per commit; the collector waits for N final nodes - the 0.1.2 numbers should hold per node; to be measured |
| Node content | `origin`, `template`, `item_index` / `iteration` | + `scope` (the whole path); commit causes + `scope`, `after` |

#### Open questions - with suggested answers

1. **Instance names:** `research[0]` (body name + index) or
   `per_question[0]/research` (map name + index + body name)? *Suggestion:
   `research[0]`* - short, works in `${...}` unchanged, mirrors `critique#2`;
   the map a node belongs to is in its node (`template`) and shown in the UI.
2. **Item results of a body:** the final task's result only, or a dict of
   all body results per item? *Suggestion: the final task's* - the same rule
   as loops; whoever needs more returns it from the final task.
3. **Outer `${item}` in a nested map:** allow `${item.outer}`-style access?
   *Suggestion: no, pass it in explicitly* - keeps the rewriting simple and
   the dependencies visible.
4. **Order of work:** *Suggestion:* (1) one rewrite function for both levels
   (refactoring, no behaviour change); (2) `scope` in every node and the
   trigger in commit causes (also for today's maps and loops); (3) map
   bodies; (4) absorption of failures inside items; (5) nesting (maps/loops in
   bodies); (6) Python API; each with its own tests, the scaling benchmark
   again after (3).

### 2c. Adding tasks to a running run

```
POST /workflows/{id}/tasks        {"tasks": [...], "author": "planner"}
```

- The tasks are validated and committed (cause: `added`, the author) - for
  an agent that plans the next steps, or a person fixing a run without
  restarting it.
- Only new nodes; they may depend on existing ones. Not on a finished run
  (to continue a finished run, replay it - a branch, see below).
- Python builder: `run.add(...)` on a running workflow - to be designed.

### Replay is a branch

- Replaying from v0 with a corrected definition is already a new run linked
  to the original - in git terms a branch. With versions, a replay can also
  start from a version (`from_version`).
- A replay recomputes its expansions: if a task finds 6 documents instead of
  5, the replay's graph differs. Correct - but the replay view shows the two
  histories side by side.
- Reuse of results works per node id (`summarise[3]` reuses
  `summarise[3]`'s result when its inputs are unchanged).

### Archive and UI

- The archive manifest references the run's ref and commit chain; the objects
  themselves are in `objects/` (see Organisation).
- The run page shows the history (v0, v1 ... with causes), the graph at
  HEAD, and instances grouped under their template.
- API: `GET /workflows/{id}/graph?version=N`, `GET /workflows/{id}/history`,
  later `GET /workflows/{a}/diff/{b}`.

## 3. Cancel a task

> **Implemented** as described; a cancel nothing absorbs ends the run
> `cancelled` once the rest has finished.

Since 0.0.10 a task cancel stops the task and **cancels its run** (the
hard-fail policy). With join rules it can mean the task only: it stops if
running, its status is `cancelled`, its dependents are resolved by their join
rule (blocked by default) - the run continues. `POST /workflows/{id}/cancel`
stays as it is.

## Where it might break Gleitzeit

> A pre-implementation analysis. The points below were resolved by the
> groundwork and the steps that followed (0.0.12 - 0.1.0).

From a read of the code (DependencyWorker, resolution, replay, archive,
reconciliation, API, client, UI) and runs against a live instance. Line numbers
refer to 0.0.9 and are given to find the places, not as a fixed plan.

### Found on the way and fixed in 0.0.10

A task cancel was ignored for running tasks (they finished, the run
completed) and hung the run for waiting ones; undispatched tasks could not be
cancelled; a signal timeout overwrote `cancelled`; cancelling a run
overwrote `skipped`; the client waited for `completed_with_skips` runs until
its timeout. Found then and fixed in 0.0.12: the reconciliation worker's
`mark_workflow_completed` always wrote `completed`, never
`completed_with_skips`, and the `WorkflowStatus` enum had no
`completed_with_skips` (it now has it and `completed_with_failures`).

### Cross-cutting

- **Readiness is checked in three places** - initial dispatch (and replay),
  after a completion (`find_ready_tasks`), resume - each with
  "all dependencies in `tasks:completed`". One function for all three.
- **Readiness is only re-checked when a dependency *completes*.** A
  dependency that ends skipped, failed, blocked or cancelled never triggers
  a check of its dependents - an `all_done` or quorum join whose last
  dependency failed would wait forever. Every terminal outcome must
  re-evaluate the dependents.
- **The loader drops unknown task fields.** `transform_task` builds a fixed
  dict; `join`, `map`, `loop` must be added there, or they silently do
  nothing.
- **Final statuses are listed in many places** (`TERMINAL_WORKFLOW_STATUSES`,
  `archive.TERMINAL`, `replay.FINISHED`, the client's waits, `Run.ok`, the UI,
  reconciliation's Lua lists). The `completed_with_skips` timeout bug (fixed in
  0.0.10) is what happens when one is missed: one list in the code, the API
  exposes it for the UI.
- **The reconciliation worker re-enforces the old rules**: it fails any
  running run with `failed_tasks > 0` (~488, ~556), treats
  `completed < total` without active tasks as a zombie, sums counters without
  `scheduled` and `cancelled`. It must use the DependencyWorker's completion
  logic - otherwise it "repairs" correct runs into failed ones.

### Join rules

- **Skip propagation skips the whole downstream cone** (`_resolve_without_running`,
  a BFS over all descendants). It must stop at a task whose join can still be
  met.
- **Hard fail**: `handle_task_failure` blocks every unstarted task and fails the
  run at once; `check_workflow_completion` fails a run with any failed or
  blocked task. Both must ask "was this failure absorbed by a join?".
- **Counters**: `failed_tasks > 0` means "the run failed" today
  (reconciliation, `event_monitor.py` ~242). With `completed_with_failures`
  that meaning changes.
- **Idempotency**: `handle_task_failure` increments `failed_tasks` without a
  guard (completion has one) - a redelivered failure would be counted twice.
- **Resume** re-derives "blocked" from the join rules; **replay** re-runs
  failed dependencies by default.
- **References to optional dependencies**: `${dep.x}` to a skipped or failed
  dependency fails the task - validation should warn for tasks under a
  tolerant join (use `inputs`).

### The versioned run graph - what it resolves, what still changes

| Found in the analysis | With commits |
|---|---|
| Dedup sets `tasks:running` / `tasks:completed` drop a second run of a task | **resolved** - iterations are new nodes, each runs once |
| One state hash, one attempts list, one result per task | **resolved** - per node, as today |
| `task_record.get_input` assumes upstream results never change | **resolved** - they never change |
| The loader rejects cycles and self-references | **resolved** - no cycles; loops are unrolled by commits |
| `${ref}` always reads "the latest" result | **resolved** - `${critique}` means the collector (last iteration); `${critique#1}` a node |
| `total_tasks` / `pending_tasks` fixed at submission; completion `accounted >= total` | **changes**: raised in the commit, atomically, before new nodes run |
| `dependency:graph` hash written once | **changes**: extended by each commit (same transaction) |
| Readers iterate the definition's tasks: API task list, task->workflow index (loader only), lost-task detection, counts, run index, archive (`run_keys`, `delete_run`, manifest), replay, client `Run` (by name) | **changes**: all read the graph at HEAD through one function (`run_graph(run, version=None)`), and the per-run task index includes committed nodes |
| Replay plans by definition key | **changes**: by node id; histories can differ |
| Collector readiness ("all instances") | **new**: membership-based dependencies |

The "changes" rows are the groundwork: the same refactoring the analysis asks
for anyway, with a clear target - every reader goes through `run_graph()`.

### Task cancel (per task)

- Dependents resolved by their join rule instead of cancelling the run (~1391-1422).
- `cancelled` must count towards completion (~986) and in reconciliation.
- `cancel_remaining` (join rules) uses the same stop mechanism as 0.0.10
  (the worker's 1 s cancel check).

### What does not break

- Results, blobs, the archive format for completed runs, signals, timers,
  retries of a single task, validation tasks with the default join: existing
  workflows have v0 only and the default join - they behave as today.
- Lost-task detection works per execution id - fine for committed nodes once
  it reads the graph at HEAD.

## Order

> Steps 0-5 are built; step 6 is not.

0. **Groundwork** (no new features): one readiness function for all dispatch
   paths; re-check dependents on *every* terminal outcome; one list of final
   statuses; reconciliation using the DependencyWorker's completion logic;
   an idempotency guard for failures; **`run_graph()` as the only way to read
   a run's graph** (v0 only at first), and the per-run task index; the
   **Redis persistence check** at `serve` start.
1. **Join rules** - the core change; quorum and merges are what agents need.
2. **Task cancel per task** - small once joins define what a cancelled
   dependency means.
3. **Commits**: `commit_nodes()`, history and graph API, archive - first used
   by **adding tasks** (2c), the simplest use.
4. **Map** - commits made by the DependencyWorker; collectors.
5. **Loops** - map's mechanism plus the `until` check.
6. Later, on the same objects: **diff** between runs; **result reuse by
   execution key** in replays; **definition refs and tags** (layer 1).

Each step keeps existing workflows working unchanged; the test suite plus
end-to-end tests per pattern (the WCP numbers above) show it.

## Open questions - with suggested answers

1. **Where do commits live in Redis?** (Redis is primary - see Persistence.) *Suggestion: a list per run* (ordered,
   append-only, cheap to read whole); a stream would add consumer semantics
   nobody needs.
2. **Node id format** (`summarise[3]`, `critique#2`)? *Suggestion: as shown* -
   readable in the UI and in `${...}`; added nodes must not use `[` or `#`.
3. **May tasks be added to a failed run** (to repair it in place)?
   *Suggestion: no* - resume continues a failed run, replay branches it;
   adding stays for running runs.
4. **Limits**: *Suggestion:* `max_items` and `max_iterations` required;
   a run-wide cap on committed nodes (`limits.max_nodes`, default 1000) and
   commits (default 200) in `gleitzeit.yaml`.
   *Built:* `max_iterations` is required (1-100);
   `max_items` is optional (default 100, at most 1000); a run holds at most
   `GLEITZEIT_MAX_TASKS_PER_WORKFLOW` tasks (default 10000); at most 200
   commits per run (a constant, `commits.MAX_COMMITS`).
5. **Who may add tasks?** Today one token can do everything. *Suggestion:*
   same as submitting a workflow for now; scoped tokens (e.g. "may only add
   tasks of type python/shell to run X") come with token scopes.
6. **Hashing:** *Suggestion:* sha256 of canonical JSON (sorted keys, no
   whitespace, UTF-8) - the archive's blobs already use sha256; a hash format
   change later would need a migration, so it is fixed now.
7. **Should execution keys reuse results across runs** (not only within a
   replay's lineage)? *Suggestion: not by default* - reusing a result from an
   unrelated run is surprising and has privacy implications (another
   project's data); allow it per workflow (`cache: shared`) later.
8. **Do definitions become objects already in step 3** (before refs and
   tags)? *Suggestion: yes* - storing the definition as an object costs
   nothing and gives "runs of this exact definition" immediately; refs and
   tags can follow.
