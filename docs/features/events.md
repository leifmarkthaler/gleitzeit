# Events and timelines

Every run records what happened to it as a list of events: when it started,
when each task became ready, started, completed or failed, when a retry was
scheduled, a timer fired, a signal arrived. The web UI shows them as the
workflow and task timelines; the API and the client return them as JSON, and
the WebSocket pushes them live.

```python
from gleitzeit.client import GleitzeitClient

async with GleitzeitClient() as client:
    events = await client.get_workflow_events_history(
        workflow_id, event_types=["task:completed", "task:failed"], limit=50)
    for e in events:                      # newest first
        print(e["timestamp"], e["type"], e["data"].get("worker_id"))
```

```json
{"type": "task:completed", "timestamp": "2026-12-05T10:31:07.412",
 "data": {"result": {"rows": 3}, "handler_id": "...", "protocol": "python/v1",
          "worker_id": "task_execution-1@node-a"},
 "message_id": "1733394667412-0", "source": "workflow"}
```

## Reading events

| | Run | One task |
|---|---|---|
| API | `GET /workflows/{id}/events?limit=&event_types=` - newest first | `GET /tasks/{id}/events` - oldest first |
| Client | `get_workflow_events_history(workflow_id, event_types=None, limit=100)` | `get_task_events(task_id)` |
| UI | workflow page, "Workflow Timeline" | task page, "Task Timeline" |

- `event_types` is a comma-separated filter (`task:completed,task:failed`);
  the run's events are read from its newest 100. Entries made from a task's
  state when it has no event stream are named `task_completed`,
  `task_started`, ...; the filter matches either spelling.
- A task's events carry `event_type`, `timestamp`, `data` and `event_id`.
  Tasks are addressed by their internal id (from `GET /workflows/{id}/tasks`).
- Archived runs keep their events in the run manifest; both routes read them
  from there and answer with `"archived": true`.
- There is no CLI command for events; `gleitzeit workflow status RUN` shows the
  current state of every task.

Live, as they happen: the WebSocket `/ws/events`, or in Python

```python
async for event in client.stream_workflow_events([workflow_id]):
    print(event["event_type"], event.get("task_id"))
```

Live messages have `type: "workflow_event"`, `workflow_id`, `task_id`,
`event_type`, `timestamp`, `level` and `data` (the stream also carries
`log_event` messages for errors). See [api.md](../api.md#live-events) and
[CLIENT_GUIDE.md](../CLIENT_GUIDE.md).

## The events

Run events:

| Event | When | Data |
|---|---|---|
| `workflow:started` | the dependency worker took the run | `worker_id` |
| `workflow:completed` | the run finished; `status` says how: `completed`, `completed_with_skips`, `completed_with_warnings`, `completed_with_failures` | `status`, `total_tasks`, `completed_tasks`, `skipped_tasks`, `blocked_tasks`, `failed_tasks` |
| `workflow:failed` | the run failed - a task failed and nothing absorbed it, or the definition was invalid | `status`, `failed_task_id`, counts, `error` |
| `workflow:cancelled` | the run was cancelled | `reason`, `tasks_cancelled` |
| `workflow:paused` | the run was paused ([pausing a run](pause.md)); not recorded again for a run already paused | `by`, `reason` |
| `workflow:resumed` | a failed run was resumed (`POST /workflows/{id}/retry` or `/tasks/{id}/retry`), or a paused run was resumed | after a retry: the retried, unblocked and dispatched tasks; after a pause: `by`, `parked_tasks_sent` |
| `workflow:replayed` | a replay of this run was started (a new linked run) | `replay_id`, `from_task`, `definition_changed`, `rerun`, `reused` |

Task events:

| Event | When | Data |
|---|---|---|
| `task:ready` | its dependencies are met | `is_initial`, `triggered_by`, `dependencies` |
| `task:started` | a worker starts an attempt | `protocol`, `handler_id`, `worker_id`, `execution_id` |
| `task:completed` | an attempt succeeded | `result`, `handler_id`, `protocol`, `worker_id` |
| `task:failed` | an attempt failed (from the execution worker); again when it fails for good (from the retry worker, with `retry_decision`) | `error`, `worker_id` / `retry_decision`, `metadata` |
| `task:retry_scheduled` | a retry was scheduled | `attempt`, `delay`, `wake_time`, `error` |
| `task:skipped` | a validation or a gate skipped it | `reason`, `validation_task` |
| `task:cancelled` | it was cancelled - by `POST /tasks/{id}/cancel` (`reason: user_requested`), with its run (`workflow_cancelled`) or by `cancel_remaining`; or a validation with `on_failure: block` blocked it (`data.status: blocked`) | `reason`, `status`; for a block also `validation_task`, `on_failure` |
| `task:waiting` | a signal task started waiting | `signal_name`, `signal_type`, `timeout` |
| `timer:created` | a timer task started waiting | `timer_type`, `wake_time`, `duration_seconds` |
| `timer:fired` | its timer came due | `timer_type`, `wake_time`, `fired_at`, `scheduled_at` |
| `signal:sent` | a `signal/send` task sent a signal | `signal_name`, `target_workflow`, `payload` |
| `signal:received` | a waiting task got its signal | `signal_name`, `payload` |
| `signal:timeout` | a signal wait timed out | `error` |

Not in the events:

- Tasks added while a run runs, and the instances of maps and loops: they are
  commits in the run's history (`GET /workflows/{id}/history`) - see
  [run_history.md](run_history.md).
- Which worker ran each attempt, with start, end and error: the attempts,
  `GET /tasks/{id}/attempts` - see [replay.md](replay.md).
- Log lines: `GET /tasks/{id}/logs`, `GET /system/logs`.

## A task's timeline

The task page in the UI puts a task's events in order. The same from Python:

```python
events = await client.get_task_events(task_id)        # oldest first
for e in events:
    print(e["timestamp"], e["event_type"])
# ... task:ready / task:started / task:failed / task:retry_scheduled / task:started / task:completed
```

For "how long did it wait, how long did it run, how often": `task:ready` to
`task:started` is the queue time, `task:started` to `task:completed` the run
time of an attempt, and every `task:retry_scheduled` is one more attempt.
`GET /tasks/{id}/attempts` has the same per attempt, with the worker.

## Storage

Each run's events are a Redis stream `{shard:N}:events:<run id>`, trimmed to
about the newest 10000 entries. Each event has a level - `CRITICAL` (run and
task state changes), `IMPORTANT` (ready, skipped, retries), `INFO` (timers,
waiting), `DETAIL`, `DEBUG`. The stream goes into the run manifest when the run
is [archived](archive.md) and is removed from Redis with the run.
