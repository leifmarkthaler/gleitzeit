# Recovery

What happens when a worker, a process or a whole machine dies while runs are in
flight. In short: no message is lost, a task whose attempt was lost runs again,
and a run never hangs forever. All state lives in Redis; workers keep none, so
a restarted or replacement worker picks up where the old one stopped.

| What fails | What happens |
|---|---|
| A message's processing raises or returns "not done" | It stays pending and is processed again within 30 s |
| A worker process crashes | `gleitzeit serve` restarts it; with the same worker id it re-reads the messages it held |
| A worker is gone for good (machine down) | After 60 s without heartbeat, a live worker of the same type claims its messages |
| A task's attempt is lost (worker died while running it) | Once its worker's registry entry has expired (60 s after its last heartbeat) the attempt is marked `lost` and the task is retried |
| A message keeps failing | After 5 deliveries it moves to a dead letter stream |
| A task fails | Retried if the error is transient - see [retries.md](retries.md) |

Delivery is **at least once**: a message can be processed twice (e.g. a crash
between doing the work and acknowledging it), so processing is idempotent - a
late or duplicate task result is dropped. That protects the run's record, not
the world outside: a task that ran twice has done its work twice. Tasks with
side effects (an HTTP POST, a database write, a message) should be idempotent
- e.g. send a key the other side checks - see [guarantees](../guarantees.md).

## Messages and pending entries

Workers read work from Redis Streams through consumer groups: all workers of a
type share one group (`<type>-group`), and Redis hands each message to one of
them. A message stays **pending** for that worker - in the group's pending
entries list, under the worker's consumer name - until the worker acknowledges
it after processing. The consumer name is the worker id,
`<type>-<index>@<node>` (e.g. `task_execution-0@node-a`), stable across
restarts of the same worker on the same machine.

A worker keeps up to `max_concurrent` messages running and reads a new one as
soon as a slot is free.

### Own pending messages (at start and every 30 s)

At start, and then every 30 seconds, a worker re-reads its own pending
messages (`XREADGROUP ... 0`) and processes them again - except the ones it is
running right now, which are pending until they finish. This covers:

- messages a previous run of the same worker held when it was stopped or
  killed (it has the same id after a restart);
- messages whose processing failed;
- messages it claimed from dead workers (below).

On shutdown a worker lets its running messages finish and does not leave its
consumer group, so nothing it held is dropped.

Because a worker treats every message pending under its name as its own, two
processes must never share a worker id. On one machine `serve` guarantees
that; on several machines the node part of the id does - see
[deployment.md](../deployment.md#worker-ids).

### Dead workers' messages (every 30 s)

Every worker writes a registry entry `{shard:0}:worker:registry:<type>:<id>`
on each heartbeat (every 30 s, expires after 60 s). A worker without an entry
is dead. Every 30 seconds each worker looks for messages of its group that are
pending for a dead consumer and idle for at least 60 s, claims them
(`XCLAIM`), and processes them with its own pending messages. Messages of live
workers are never claimed - they may still be working on them.

### Poison messages

A message delivered 5 times is copied to the stream
`dead_letter:tasks` (with the original stream, id, error and data) and
acknowledged, so it stops blocking.

```bash
redis-cli XRANGE dead_letter:tasks - + COUNT 10
```

## Lost task attempts

A task can be acknowledged and running when its worker dies - then there is
no pending message, but the task stays `running`. The reconciliation worker
checks every 60 seconds, and the worker the task records as running it
decides:

- **that worker is gone** (its registry entry expired - 60 s after its last
  heartbeat): the attempt is lost; its process died with the worker (the
  lifeline);
- **that worker is alive**: the task runs under its handler's own limit - it
  counts as lost only when it is still `running` long past its time limit
  (the task's `timeout` or `params.timeout`, 300 s if none, once per call of
  an `extract: json` retry) and at least an hour after it started - a result
  that never arrived;
- an attempt that names no worker (recorded before 0.5.7): after its time
  limit + 60 s.

A lost attempt is recorded as `lost` and reported as failed with
`error_type: TaskLost`. The retry worker retries it like any transient error;
with no attempts left it fails, and the run continues as its
[join rules](../patterns/join_rules.md) decide (by default the run fails).
If the result still arrives later, it is dropped.

The reconciliation worker also corrects run states and counters that disagree
with the states of their tasks.

**Stalled runs.** A run that still has open tasks but nothing running,
waiting or scheduled - and is not paused - is failed as stalled ("Workflow
stalled with no activity") once it has shown no activity for the
reconciliation's `zombie_threshold` (default 600 s). Keep it well above 60 s: a
run whose dependency worker died while starting it waits, with nothing in
flight, until another worker takes the submission over after 60 s
([configuration](../configuration.md)).

## Frozen processes

A process stopped by a signal (`SIGSTOP`, `kill -STOP`, a suspended terminal
job, a debugger) still exists but runs nothing. Gleitzeit **reports** it and
leaves it as it is - whoever stopped it meant it; resume it with
`kill -CONT <pid>`:

- **a frozen worker** shows as `frozen` in `gleitzeit ps`, `gleitzeit worker
  list` and `GET /workers/` (`state`) - also after its registry entry expired
  (the registry keeps each worker's last entry for a day; a worker stopped on
  purpose removes it). `serve` logs it once and does not restart it. Seen on
  the machine the process runs on (the check reads the process state).
- **its running tasks** are handed on like those of a dead worker: once its
  registry entry has expired (60 s after its last heartbeat) the attempt is
  lost and retried elsewhere (above). Its task processes are not stopped by
  the signal and may still finish - their result is dropped.
- **resumed later**, the worker stops an attempt that was handed on meanwhile
  (declared lost, or started again elsewhere) and reports nothing for it; it
  used to run it to the end next to its retry.
- **a frozen task process** (only the task's own process stopped): its worker
  names it in its heartbeat - `ps` shows the worker as `task frozen` with the
  PIDs - and logs it once. The task ends at its timeout unless resumed.

## Supervision

`gleitzeit serve` starts the worker processes and restarts a crashed one with
the same id - until it is back: at once for its first 3 deaths in 5 minutes,
then with growing waits (5 s, 10 s, ... up to 5 minutes), also when a restart
itself fails (a worker that cannot start while Redis refuses writes comes back
once Redis does). A worker stopped on purpose (`gleitzeit worker stop ID`, or
`POST /system/workers/{id}/stop`) is not restarted; `--restart` (or
`POST /system/workers/{id}/restart`) restarts it, e.g. to reset in-memory
state such as a circuit breaker. Either way the worker first finishes the
tasks it is running - status `stopping`, still heartbeating, so no other
worker takes them over and runs them a second time. If `serve` itself was killed and workers of
it are left over, `gleitzeit serve --restart` stops them before starting (in
Docker the container restarts).

## Redis durability

All live state - runs, tasks, results, pending messages - is in Redis, so
recovery is only as good as Redis's persistence. `gleitzeit serve` reports what
it finds at start:

| Redis setting | |
|---|---|
| `appendonly yes` | every write is in the append-only file - recommended |
| snapshots only (`save ...`) | a Redis crash loses what happened since the last snapshot |
| neither | a Redis restart loses everything |

The Docker setup runs Redis with `appendonly yes`. If Redis restarts with data
loss, runs in flight are gone; finished runs already in the
[archive](archive.md) are not affected.

## Watching it

- Live workers: `gleitzeit worker list`, `GET /workers/`.
- Lost attempts show up in `GET /tasks/{id}/attempts` with status `lost`.
- The workers log recovery (logger `gleitzeit.workers.pending_recovery`):
  re-processed pending messages, claims, dead-lettered messages.
- Pending messages of a stream:

```bash
redis-cli XPENDING "{shard:0}:task:ready" task_execution-group
redis-cli ZRANGE "{shard:0}:workers:alive" 0 -1 WITHSCORES      # live workers by last heartbeat
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Messages stay pending | Their worker still heartbeats (a hung process) - restart it: `gleitzeit worker stop ID --restart`. Or no other worker of that type runs to claim them. |
| A task stays `running` | Its worker is alive and the task within its time limit (at least an hour on a live worker) - or the reconciliation worker is not running. |
| A worker does not pick up its old messages after a restart | It came back with another id - the node name changed (host name, `GLEITZEIT_NODE_ID`). The old id's messages are claimed once it counts as dead (60 s). |
| Tasks run twice on several machines | Two machines use the same node name - set `GLEITZEIT_NODE_ID` |
