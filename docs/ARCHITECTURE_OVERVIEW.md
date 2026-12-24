# Architecture

How Gleitzeit works inside: its processes, the Redis streams that connect them,
the life of a run and where state lives. Read this to understand or change the
engine. For using it, start with [getting started](getting-started.md); the
reasoning behind join rules, the run graph, map and loops is in the design
record [decisions/control-flow.md](decisions/control-flow.md).

## The short version

Gleitzeit is a set of worker processes around one Redis. Workers do not talk
to each other: each reads messages from Redis streams through a consumer
group, changes state in Redis and writes messages for the next worker. All
state of a run - its definition, its history, the status of every task - is in
Redis, so any worker of a type can handle any message, and a crashed worker is
replaced by restarting it.

```
 client / UI ──HTTP──> API ──workflow:load──> WorkflowLoader
                                                   │ workflow:submitted
                                                   v
          ┌──────────────────────────────── DependencyWorker <──────────────┐
          │ task:ready                         ^        ^                   │
          v                                    │        │ task:permanently_ │
   TaskExecutionWorker ──task:completed────────┘        │ failed            │
          │                                             │                   │
          └──task:failed──> RetryWorker ──retry timer──> TimerWorker        │
                                                         │ task:ready       │
                                                         └─(sleep done)─────┘
                                                            task:completed
```

## The processes

`gleitzeit serve` is a supervisor (cli/serve_unified.py,
core/async_process_manager.py). At start it:

1. checks that Redis is reachable and reports how durable it is (AOF / RDB,
   core/redis_persistence.py);
2. makes sure an API token exists (core/api_token.py, see
   [authentication](authentication.md));
3. validates the sharding configuration shared by all machines;
4. refuses to start if workers of this machine are alive already
   (`--restart` stops them first);
5. starts every entry of the `workers:` list in `gleitzeit.yaml` `count`
   times, one after the other, as
   `python -m gleitzeit.workers.runner --config-key worker:config:<id>:<rand>`
   (the worker's config is stored in Redis for an hour so the child can read
   it).

It then watches the children and restarts a crashed worker until it is back
(`monitor_loop`): at once for its first 3 deaths in 5 minutes, then with
growing waits (5 s, 10 s, ... up to 5 minutes) - also when a restart itself
fails, e.g. while Redis refuses writes. A worker stopped on request is not
restarted.
`--api-only`, `--workers-only` and `--no-ui` select which processes this
machine runs; see [deployment](deployment.md) for several machines on one
Redis and [cli](cli.md) for the commands.

The default configuration (src/gleitzeit/config/gleitzeit.yaml.default) starts
10 worker types, 13 processes:

| Worker type | Class (src/gleitzeit/workers/) | Count | Reads | Does |
|---|---|---|---|---|
| `api` | api_worker.py `APIWorker` | 1 | - | FastAPI on port 8000: HTTP routes, WebSocket events |
| `ui` | ui_worker.py `UIWorker` | 1 | - | the web UI on port 8004; talks to the API |
| `workflow_loader` | workflow_loader_worker_v2.py `WorkflowLoaderWorkerV2` | 2 | `workflow:load` | validates and stores a submitted definition |
| `dependency` | dependency_worker.py `DependencyWorker` | 1 | see below | decides which tasks run; expands map and loop; finishes runs |
| `task_execution` | task_execution_worker.py `TaskExecutionWorker` | 2 (5 slots each) | `task:ready` | runs handlers |
| `retry` | retry_worker.py `RetryWorker` | 1 | `task:failed` | retries transient failures or gives up |
| `timer` | timer_worker.py `TimerWorker` | 2 | due index | fires sleeps and retry delays |
| `signal` | signal_worker.py `SignalWorker` | 1 | `signal:announced` (polled every 0.5 s) | wakes tasks waiting for a signal; signal timeouts |
| `reconciliation` | reconciliation_worker.py `WorkflowReconciliationWorker` | 1 | scan every 60 s | repairs run status and counters; finds lost tasks |
| `archive` | archive_worker.py `ArchiveWorker` | 1 | `objects:outbox` | backs up commits; anchors evidence seals; seals finished runs left unsealed; archives finished runs (sealed and verified); trims streams |

`api` and `ui` always run once per machine (they bind a fixed port). Two
optional processes are not in the `workers:` list: the Loki log exporter
(`logging.loki.enabled`; logs: [features/logs.md](features/logs.md)) and the Redis monitor (`redis.monitoring.enabled`).

### Worker ids and the registry

A worker's id is `<type>-<index>@<node>`, for example
`task_execution-0@build-host`. The node is `GLEITZEIT_NODE_ID`, else the host
name (core/worker_registry.py `make_worker_id`). The id is stable across
restarts on one machine - a restarted worker picks up its own pending
messages - and distinct between machines that share a Redis. It is also the
worker's consumer name in every consumer group. The process name in
`gleitzeit ps` is `worker_<type>-<index>`.

Every worker is a `BaseWorker` (workers/base.py). Its heartbeat (every 30 s):

- refreshes its registry entry `{shard:0}:worker:registry:<type>:<id>` (a hash:
  type, id, host, pid, shards; 60 s TTL) and the index `{shard:0}:workers:alive`;
  a worker is alive exactly while its entry exists;
- writes `{shard:0}:worker:metrics:<id>`;
- checks `{shard:0}:worker:command:<id>` for `stop`, `restart` or `reload`
  (sent by `gleitzeit worker stop [--restart]` and the
  `/system/workers/{id}/stop|restart|reload` routes).

## Redis streams and consumer groups

Work moves through Redis streams. Each stream is sharded 16 ways:
`{shard:N}:<name>` with N = md5(run id) mod 16 (core/sharding.py). The hash tag
`{shard:N}` puts every key of a run - its streams, state and tasks - in one
Redis Cluster slot, so Lua scripts and transactions over them work. A stream
worker reads all 16 shards of its streams in the consumer group
`<type>-group`.

| Stream | Written by | Read by |
|---|---|---|
| `workflow:load` | API (submit) | WorkflowLoader |
| `workflow:submitted` | WorkflowLoader | DependencyWorker |
| `task:ready` | DependencyWorker, TimerWorker (retries) | TaskExecutionWorker |
| `task:completed` | TaskExecutionWorker, TimerWorker (sleeps), SignalWorker, DependencyWorker (collectors) | DependencyWorker |
| `task:failed` | TaskExecutionWorker, SignalWorker (timeouts), ReconciliationWorker (lost tasks), DependencyWorker (validation `on_failure: fail`) | RetryWorker |
| `task:permanently_failed` | RetryWorker, DependencyWorker (a map that cannot expand) | DependencyWorker |
| `task:cancelled` | API, TaskExecutionWorker, DependencyWorker | DependencyWorker |
| `workflow:cancelled` | API | DependencyWorker |
| `workflow:resume` | API (`/retry`) | DependencyWorker |
| `workflow:tasks_added` | API (add tasks) | DependencyWorker |
| `objects:outbox` | the commit script (core/commits.py) | ArchiveWorker (group `archive-backup`) |
| `workflow:completed`, `workflow:failed`, `task:blocked`, `signal:waiting` | DependencyWorker, ReconciliationWorker, TaskExecutionWorker | nobody: notifications for observers |

Workers without a stream (api, ui, timer, signal, reconciliation) return no
streams from `get_base_streams()` and run their own loop. The ArchiveWorker
reads only the outbox, with its own loop.

### The consumption loop

`BaseWorker.run()` keeps up to `max_concurrent` messages in flight. As soon as
a slot is free it reads more (`XREADGROUP ... count=min(batch_size, free)`),
so one slow message - an LLM call - does not hold up the others. A message is
acknowledged (`XACK`) only after `process_message()` returned True.

Delivery is at least once (workers/pending_recovery.py):

- A message not acknowledged stays in the worker's pending list. The worker
  re-reads its own pending messages at start and every 30 s, skipping those
  still running.
- Messages held by a dead consumer (no registry entry, idle at least 60 s)
  are claimed (`XCLAIM`) by a live worker of the same group. Live consumers'
  messages are never claimed.
- A message delivered 5 times is copied to `dead_letter:tasks` and
  acknowledged.

Every handler of a message must therefore be safe to run twice. The guards
are listed under [recovery](#recovery-and-reconciliation).

## The life of a run

```
submitted ──> loaded ──> running ⇄ waiting / scheduled ──> completed
 (API)       (Loader)   (DependencyWorker)                   completed_with_skips
                                                             completed_with_warnings
                                                             completed_with_failures
                                                             failed / cancelled
```

The statuses are listed in one place, core/statuses.py: active = pending,
submitted, loaded, running, waiting, scheduled, paused; final = completed,
completed_with_skips, completed_with_warnings, completed_with_failures, failed,
cancelled.

**Submit.** `POST /workflows/submit` (api/routes/workflows.py `_enqueue`)
writes the run state `submitted` and the `workflow:load` entry in one
transaction. A run id that exists (live or archived) is refused.

**Load.** The WorkflowLoader validates and transforms the definition: names,
fields, references, join rules, map and loop specs and bodies (with the first
item checked), task timeouts (own `timeout:`, else the handler's configured
default, else 300). It stores the definition in `workflow:data`, writes
version 0 of the run's history (`commits.commit_definition`), sets status
`loaded`, adds the run to the live index (`index_live`) and the task index
(`run_graph.index_tasks`) and emits `workflow:submitted`. A validation error
ends the run `failed`. The field reference is [workflows](workflows.md).

**Start.** The DependencyWorker stores the dependency index, applies a replay
plan if the run is a replay (core/replay.py), writes the run's state (status,
counters, every task pending) and then dispatches the tasks without
dependencies to `task:ready`, each counted as it is sent.

**Run a task.** The TaskExecutionWorker skips tasks of finished runs and
tasks already completed or cancelled. It records an attempt
(core/task_record.py), picks the handler by protocol and runs it. Every second
it checks whether the task was cancelled and kills the running python or shell
process if so. Then:

- success: result into `task:status:<id>` (large results as blobs), emit
  `task:completed`;
- failure: emit `task:failed`;
- a timer task: a timer is scheduled (status `scheduled`); the TimerWorker
  completes it;
- `signal/wait`, `wait_any`, `wait_all`: status `waiting`; the
  SignalWorker completes it;
- `signal/send` and `signal/broadcast`: delivered through core/signals.py.

Handlers live in src/gleitzeit/handlers/: python, shell, http, ollama, vllm,
openai, kev, json, file, validation, timer, signal, and the research sources
pubmed, openalex, arxiv, crossref, academic (see the handler docs, e.g.
[python](handlers/python.md)).

**Files.** A Python, shell or HTTP task (and `pubmed/fulltext`, `arxiv/pdf`)
gets an empty output folder per attempt; what is in it when the attempt
completes is stored by its SHA-256 in the archive's store
(`files/sha256/<ab>/<rest>`, written once) and recorded with the task
(`files`: name, sha256, size, type). A task that reads files (`files:`) gets
them loaded by hash into an input folder and records what it read
(`input_files`). Files over 200 MB are recorded, not stored -
[files](features/files.md).

**Failures and retries.** The RetryWorker reads `task:failed`, classifies the
error (only transient errors are retried) and applies the task's `retry`
settings and a retry budget (core/stateless_retry_service.py). A retry is a
timer of type `retry`; when it fires, the TimerWorker puts the task back on
`task:ready`. A failure it gives up on goes to `task:permanently_failed`. See
[retries](features/retries.md).

**Decide the dependents.** On every final outcome of a task (completed,
failed for good, cancelled, skipped, blocked) the DependencyWorker evaluates
the join rule of each dependent (core/joins.py `evaluate`): ready, wait, skip,
block or cancel. Skipped, blocked and cancelled tasks are decided in turn for
their own dependents. A failure is *absorbed* when every dependent tolerates
it or the task is `optional` with no dependents (set `tasks:absorbed`) -
for a task of the definition, only the definition's dependents count (an
added task tolerates failures of added tasks only); a failure nothing absorbs ends the run `failed` at once. `cancel_remaining`
cancels the dependencies still open once a quorum is met. Validation gates
(`validation/gate`) skip the tasks their rules disable. Ready tasks are
admitted and dispatched; each counts in the in-flight counter that fits it
(`run_progress.dispatch_counter`: running, scheduled or waiting). See
[join rules](patterns/join_rules.md) and [branching](patterns/branching.md).

**Map and loop.** A map or loop task is a *collector*: it never goes to a
TaskExecutionWorker. When its dependencies are met the DependencyWorker:

- map (`_expand`): resolves the list and commits one instance per item,
  `name[i]`, or a whole body per item; nested maps and loops go up to 3
  levels (core/mapping.py, core/scopes.py). The collector has status
  `mapping`;
- loop (`_loop_step`): commits iteration 1 (`name#1`), status `looping`.
  After each iteration it checks `until` and commits the next one, up to
  `max_iterations` (core/loops.py);
- collect (`_collect`): when the instances are final under the collector's
  join rule, it completes the collector with the results in item order
  (`None` for an absorbed failure, `[]` for zero items) and emits
  `task:completed` for it like any task.

Each step runs once per collector: `_once` adds the collector to a guard set
(`tasks:expanded`, `tasks:loop_steps`, `tasks:collected`) and releases it if
the step fails, so the redelivered message does it. This keeps several
DependencyWorkers from expanding the same map twice. See [map](patterns/map.md)
and [loop](patterns/loop.md).

**Add tasks.** `POST /workflows/{id}/tasks` (and `client.add_tasks`) commits
new tasks while the run is running, waiting or scheduled, then emits
`workflow:tasks_added` so the DependencyWorker dispatches the ready ones.

**Finish.** After each outcome the DependencyWorker counts the tasks by
status (`run_progress.count_tasks`) and asks `run_progress.final_status`:
`None` while tasks are open, else

| Final status | When |
|---|---|
| `completed` | every task completed |
| `completed_with_skips` | something was skipped (or an absorbed cancel) |
| `completed_with_warnings` | a loop ended at its limit without meeting its `until`, nothing failed |
| `completed_with_failures` | failures happened, all absorbed |
| `failed` | a failure or block nothing absorbed |
| `cancelled` | a cancel nothing absorbed, after the rest has finished |

It sets the status with a Lua script (`_FINISH_LUA`) only if `total_tasks` is
unchanged and the run is not final already, so adding tasks and finishing
exclude each other. Then it emits `workflow:completed` and marks the run
finished (`workflows:finished`), where the ArchiveWorker finds it. A run
cancel (`POST /workflows/{id}/cancel`) sets `cancelled` at once; the
DependencyWorker then cancels the open tasks.

**Resume and replay.** `POST /workflows/{id}/retry` continues a failed run in
place (`workflow:resume`). A replay is a new run linked to the old one, with a
plan applied at start ([replay](features/replay.md)).

## The run graph

A run's graph is version 0 (the definition as submitted) plus the commits
made while it runs (core/commits.py, core/objects.py, core/run_graph.py).
Commits only add tasks: map instances, loop iterations, tasks added through the
API.

- **Objects** are canonical JSON addressed by their sha256: the definition,
  one node per task, the commits. Execution (status, attempts, results) is
  attached to task ids and never part of a hash.
- **A commit** records its parent, its nodes and its cause: `kind` (map,
  loop, added), the collector, its `scope` inside nested bodies and `after`,
  the task whose completion triggered it.
- **HEAD** is the run state's `graph_head` / `graph_version`. `commit_nodes`
  is one Lua script: it applies only if HEAD is still the expected parent
  (compare-and-swap) and the run is in an addable status, and in the same
  step adds the nodes to the dependency index, the task index and the
  counters, and writes an outbox entry. At most 200 commits per run (`GLEITZEIT_MAX_COMMITS_PER_RUN`).
- **Verify**: `verify_chain` re-hashes every object and checks the parent
  chain. `GET /workflows/{id}/history?verify=true` also compares HEAD with
  the backup: in_sync, behind or differs.
- **Backup**: the ArchiveWorker reads `{shard:N}:objects:outbox` and copies
  each commit's objects to the archive store (`objects/sha256/<ab>/<rest>`)
  and the run's ref (`refs/runs/<id>.json`), acknowledging after the write.
  The same stream carries evidence seals (core/evidence.py): each is written
  once to `seals/<run>/<version>.json`, read back, and the run marked
  `anchored`; a seal that differs from the archive's copy marks the run
  `mismatch` and is not retried. See [features/evidence.md](features/evidence.md).

Every reader of a run's tasks goes through core/run_graph.py, never through
the stored definition directly. The DependencyWorker caches the parsed graph
per run, keyed by HEAD. Internally a task has a UUID id and a *key*, the name
the author wrote; messages, `${...}` and `inputs[...]` use the key. User
documentation: [run history](features/run_history.md).

## State in Redis

Everything that belongs to a run carries the run's hash tag `{shard:N}`. The
families, at a high level:

| Keys | What |
|---|---|
| `{shard:N}:workflow:state:<run>` | run state hash: status, timestamps, counters (`total_tasks`, `pending_tasks`, `running_tasks`, `waiting_tasks`, `scheduled_tasks`, `completed_tasks`, `failed_tasks`, ...), `graph_head`, `graph_version` |
| `{shard:N}:workflow:data:<run>` | the transformed definition |
| `{shard:N}:workflow:dependency:graph:<run>` | dependency index (derived) |
| `{shard:N}:workflow:tasks:<run>` | per-run task index |
| `{shard:N}:workflow:tasks:<set>:<run>` | task sets: `completed`, `failed`, `failure_counted`, `absorbed`, `running`, `blocked`, `skipped`, `cancelled`, `pending`, `waiting`; once-guards `expanded`, `loop_steps`, `collected` |
| `{shard:N}:workflow:graph:{objects,commits,nodes}:<run>` | the run graph |
| `{shard:N}:workflow:signals:<run>` | stream of signals delivered to the run |
| `{shard:N}:workflow:blobs:<run>`, `{shard:N}:blob:<run>:<sha256>` | large values (over 64 KB of JSON, core/blobs.py) |
| `{shard:N}:task:status:<task>` | task hash: status, result (or a `$blob` reference), error, timestamps |
| `{shard:N}:task:attempts:<task>` | the task's attempts (core/task_record.py) |
| `{shard:N}:events:<run>` | event timeline (about 10000 entries), also published on pub/sub `gleitzeit:events` for WebSockets ([events](features/events.md)) |
| `{shard:N}:timer:metadata:<run>:<task>`, `{shard:N}:timer:due` | timers and the per-shard due index |
| `{shard:N}:signal:waiters:<run>:<name>` | tasks waiting for a signal |

Indexes, so nothing needs a keyspace SCAN:

- `{shard:N}:workflows:by_status:<status>`, `{shard:N}:workflows:by_time`
  (live runs), `{shard:N}:workflows:finished`;
- `{shard:N}:archive:runs`, `{shard:N}:archive:summaries` (archived runs,
  core/run_index.py);
- `{shard:0}:index:task_workflow` (task -> run), `{shard:0}:index:workflow_shards`;
- `{shard:N}:objects:outbox`.

Global keys: the worker registry and commands (`{shard:0}:worker:*`),
`signal:registry:<run>:<name>` and `signal:announced`, the signal timeout
index `{shard:0}:global:signal:timeouts`, retry bookkeeping `retry:*` (not
sharded), and `dead_letter:tasks`.

Runs leave Redis through archiving, not through TTLs: `core/archive.delete_run`
removes every per-run key (`run_keys`) and the run's entries in the indexes.
Only the worker registry, worker configs, signal registry entries and some
retry metrics expire by TTL.

## Signals and timers

**Timers** (core/timers.py, workers/timer_worker.py). A timer is its metadata
hash plus an entry in its shard's due index (sorted set by wake time), written
in one transaction. Every second each TimerWorker asks the due indexes for
timers whose time has come and fires each once (Lua check-and-delete, so
several TimerWorkers are safe). A sleep timer completes its task
(`task:completed`); a retry timer puts the task back on `task:ready`. Every
300 s a re-index adds any metadata missing from the index. See
[timers](features/timers.md).

**Signals** (core/signals.py, workers/signal_worker.py). `deliver()` appends
the signal to the run's `workflow:signals` stream and announces it
(`signal:registry:<run>:<name>`, set `signal:announced`). It is used by the
`signal/send` and `signal/broadcast` handlers and from outside (`POST
/workflows/{id}/signals/{name}`, `client.send_signal`, `gleitzeit signal
send`). One SignalWorker is leader (`{shard:0}:global:signal:leader`); it
reads the announced signals, matches them to waiting tasks and completes those
(`task:completed`). Waits that time out become `task:failed`. See
[signals](features/signals.md).

## Recovery and reconciliation

What keeps a run correct when workers crash or messages arrive twice:

1. **At-least-once delivery** with own-pending re-reads, claiming from dead
   consumers and the dead-letter stream (above).
2. **Idempotency guards**: a completion counts once (`tasks:completed` SADD),
   a failure counts once (`tasks:failure_counted`), map and loop steps run
   once (`_once`), commits are compare-and-swap on HEAD, the finish is
   `_FINISH_LUA`. The TaskExecutionWorker skips redelivered tasks that already
   completed.
3. **Retries** of transient failures through the RetryWorker and TimerWorker.
4. **Reconciliation** (workers/reconciliation_worker.py). Every 60 s, with a
   lock per shard, it walks the active runs through the `workflows:by_status`
   indexes. It recounts the tasks and corrects status and counters with the
   same `run_progress` rule as the DependencyWorker (it never rewrites the
   completed or failed counts), finishes runs the DependencyWorker missed,
   and marks runs `waiting` or `scheduled`. A task still `running` whose
   attempt can no longer end is a **lost attempt**: its worker is gone (60 s
   after its last heartbeat), or, under a live worker, it is still running
   60 s past the longer of its time limit and one hour (its result never
   arrived); it is recorded as lost and reported on `task:failed`, so it is
   retried. A result that arrives later is dropped as a duplicate.
5. **Durability** is Redis persistence; `serve` reports it at start. The
   run history is also backed up to the archive within seconds of each commit.

See [recovery](features/recovery.md).

## The archive

The ArchiveWorker (workers/archive_worker.py, core/archive.py) runs every
`archive.interval_seconds`:

- runs finished longer ago than `archive.keep_in_redis_days` are written to
  the archive store (filesystem or S3: a manifest with state, tasks, events,
  plus blobs) and deleted from Redis;
- stream entries older than `archive.keep_stream_entries_days` are trimmed,
  but only up to the oldest entry a consumer group still needs;
- once a day, archived runs older than `keep_in_archive_days` are dropped and
  unreferenced blobs and objects swept.

Archived runs stay readable through the API (history, lineage, replay). See
[archive](features/archive.md).

## The API and the UI

The APIWorker runs the FastAPI app (api/main.py) with uvicorn. Routers:
`/workflows`, `/tasks`, `/system`, `/workers`, `/health`, files (`/files`,
`/workflows/{id}/files`), `/metrics`, the WebSocket `/ws/events`. Every route except the basic `/health` probes needs the API
token; the WebSocket checks it too. The API writes
to Redis directly - submit, cancel, add tasks (a commit), signals, resume,
replay - and reads run state, history, the graph and the archive. WebSocket
clients get events from pub/sub `gleitzeit:events`. Routes are listed in
[api](api.md); the Python client in [client guide](CLIENT_GUIDE.md).

The UI (ui/api/app.py, ui/templates, ui/static) is a separate web app that
reads everything through the API (`GLEITZEIT_API_URL`, default the local API
port) and connects to the API's WebSocket for live updates.

The Python API (`@gz.workflow`, src/gleitzeit/builder.py) runs the workflow
function once, locally, to record the graph and produces the same definition
a YAML file holds; it is submitted like any other. See
[Python API](PYTHON_API.md).

## Where to look in the code

All paths under src/gleitzeit/.

| Path | What |
|---|---|
| cli/serve_unified.py, core/async_process_manager.py | `gleitzeit serve`, starting and supervising workers |
| cli/ | the other commands (ps, stop, logs, worker, signal, ...) |
| workers/base.py, workers/pending_recovery.py, workers/runner.py | the worker base: consumption loop, ACK, registry, commands, pending recovery |
| workers/*_worker.py | one module per worker type |
| core/sharding.py | key and stream names, shards |
| core/statuses.py | run and task statuses |
| core/joins.py | join rules |
| core/run_progress.py | counting tasks, in-flight counters, final status |
| core/run_graph.py | reading a run's graph |
| core/commits.py, core/objects.py | commits, HEAD, verify, outbox |
| core/mapping.py, core/loops.py, core/scopes.py | map, loop, bodies and nesting |
| core/resolution.py | resolving `${...}` references |
| core/task_record.py | attempts |
| core/blobs.py | large values |
| core/timers.py, core/signals.py | timers and signal delivery |
| core/stateless_retry_service.py | retry policy and budget |
| core/archive.py, core/run_index.py | archive store, run deletion, run indexes |
| core/replay.py, core/workflow_state.py | replay plans, resume |
| core/event_store.py | the event timeline |
| core/files.py | files of a run: output and input folders, storage by SHA-256 |
| core/report.py, core/run_checks.py | a run's report and its checks |
| core/agents.py | the Agents view: which tasks are agents, their models |
| core/circuit_breaker.py | the circuit breaker of model handlers |
| core/worker_registry.py, core/worker_commands.py | registry, worker ids, commands |
| core/redis_persistence.py, core/api_token.py | durability check, API token |
| handlers/ | python, shell, http, ollama, vllm, openai, kev, json, file, validation, timer, signal, pubmed, openalex / arxiv / crossref (scholarly.py), academic |
| api/ | FastAPI app and routes |
| ui/ | the web UI |
| builder.py | the Python API (`@gz.workflow`) |
| client/ | `GleitzeitClient` |
| config/gleitzeit.yaml.default | default configuration, the `workers:` list |
