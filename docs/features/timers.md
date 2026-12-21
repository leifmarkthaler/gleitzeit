# Timers

A timer task waits for a duration or until a point in time, then completes and
its dependents run. While it waits no worker is busy with it: the task is
`scheduled`, and so is the run when nothing else is in flight.

```yaml
name: delayed-notification
tasks:
  - name: process
    type: python
    params:
      code: |
        result = {"processed": True}

  - name: wait
    type: timer
    method: timer/sleep
    depends_on: [process]
    params:
      duration: 300             # seconds

  - name: notify
    type: http
    method: http/post
    depends_on: [wait]
    params:
      url: https://api.example.com/notify
```

## Timer tasks

All are `type: timer` with a `method`:

| Method | Params | Waits |
|---|---|---|
| `timer/sleep` | `duration` (seconds, at most `handlers.timer.config.max_duration`, default 86400) | for the duration |
| `timer/wait_until` | `timestamp`: ISO 8601 string or Unix time | until that moment; a time without a zone is the worker's local time, so give one (`2026-12-24T18:00:00+00:00`) |
| `timer/schedule` | `interval`, optional `start_time`, `max_runs` | once, at `start_time` or after `interval` - repeating runs are not implemented |

When the timer fires, the task's result is
`{"timer_fired": true, "timer_type": "sleep", "fired_at": "<ISO time>"}`.
A `duration` of 0, or a `timestamp` already past, completes at once.

The wait is not limited by the task field `timeout:` (1-3600 s) - that limits
handlers, and a timer task has no handler running while it waits.

In a Python workflow there is no helper of its own; use `gz.custom`:

```python
import gleitzeit as gz

# inside a @gz.workflow function
wait = gz.custom("timer", method="timer/sleep", duration=300, name="wait")
```

## Cancelling

A waiting timer task can be cancelled on its own (`POST /tasks/{id}/cancel`,
`client.cancel_task`); when the timer comes due it is skipped, and the task's
dependents follow their [join rules](../patterns/join_rules.md). The same
happens to the timers of a cancelled run: a timer whose task is already
finished (cancelled, skipped, ...) is dropped when it comes due. A task
cancelled while it waits for an automatic retry stays cancelled, also while
its run is still active: the retry is not scheduled over the cancel, and a
retry timer that comes due does not put it back on `task:ready`.

## How timers fire

1. When a timer task starts, the execution worker stores the timer: a metadata
   hash `{shard:N}:timer:metadata:<run>:<task>` (the source of truth), an entry
   in the shard's due index `{shard:N}:timer:due` (a sorted set, score = wake
   time) and the run's pending set `{shard:N}:timer:pending:<run>` - in one
   transaction.
2. Every second each TimerWorker asks every shard's due index for timers that
   are due (in pages of 100). The cost depends on the number of
   due timers, not on the size of Redis.
3. A Lua script (`workers/lua/get_and_delete_timer_if_expired.lua`) re-checks
   the metadata and deletes metadata and index entry atomically - so with
   several TimerWorkers each timer fires exactly once.
4. The worker completes the task (a sleep) or puts it back on `task:ready`
   (a retry).

Nothing expires on its own. A lost index entry only delays a timer: every 5
minutes (and at start) metadata without an index entry is indexed again, and
the Lua script repairs stale entries. A timer that cannot be fired is tried up
to 5 times. When Redis has lost its cached scripts (a restart, a failover,
`SCRIPT FLUSH`), the worker sends the script itself and timers keep firing.

The same timers carry the delays of automatic retries (`timer_type: retry`) -
see [retries.md](retries.md).

The default configuration runs two TimerWorkers per `serve` (`workers:` entry
`timer`, `count: 2`); more are safe.

## Signals or timers

A timer waits for time; a [signal](signals.md) waits for an event (a person,
another task or system). For "wait for an answer, but at most a day" use a
`signal/wait` with `timeout`.

## Inspecting

- The run's events (`GET /workflows/{id}/events`) include `timer:created`
  (`timer_type`, `wake_time`, `duration_seconds`) and `timer:fired` - see
  [events.md](events.md).
- The task's state has `wake_time`.
- Redis:

```bash
redis-cli ZRANGE "{shard:3}:timer:due" 0 -1 WITHSCORES      # timers of shard 3 by wake time
redis-cli HGETALL "{shard:3}:timer:metadata:<run>:<task id>"
```

`timer_type` in the metadata is `sleep`, `wait_until`, `schedule` or `retry`.

## Troubleshooting

| Symptom | Check |
|---|---|
| A timer does not fire | Is a TimerWorker running (`gleitzeit worker list`)? Is the entry in the due index with a past score? Its logs: `gleitzeit logs worker_timer` |
| It fires late | Timers fire within about a second of their wake time while TimerWorkers run; after a TimerWorker outage, due timers fire when one is back |
| A task stays `scheduled` after its time | Its metadata is gone but the task was not completed - look for errors in the TimerWorker log; cancel the task or the run |
