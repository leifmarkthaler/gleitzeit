# Python client

`GleitzeitClient` is the whole HTTP API as async Python methods: submit
definitions, read statuses and results, cancel, resume, replay, send signals,
follow live events. This page lists its methods by topic.

To write and run workflows in Python, workflows as functions are simpler
(`@gleitzeit.task`, `@gleitzeit.workflow`, `run["name"]`):
[PYTHON_API.md](PYTHON_API.md). They use this client underneath.

## Submit, wait, read results

```python
import asyncio
from gleitzeit.client import GleitzeitClient

WORKFLOW = {
    "name": "pipeline",
    "tasks": [
        {"name": "numbers", "type": "python", "params": {"code": "result = list(range(10))"}},
        {"name": "total", "type": "python", "depends_on": ["numbers"],
         "params": {"code": "result = sum(inputs['numbers'])"}},
    ],
}

async def main():
    async with GleitzeitClient() as client:              # api_key=... from another machine
        submitted = await client.submit_workflow(WORKFLOW)
        workflow_id = submitted.workflow_id

        status = await client.wait_for_workflow(workflow_id, timeout=120)
        print(status.status)                             # completed

        for task in await client.get_workflow_tasks(workflow_id):
            result = await client.get_task_result(task["task_id"])
            print(task["name"], task["status"], result)  # total completed 45

asyncio.run(main())
```

A definition is the same as a YAML file, as a dict ([workflows.md](workflows.md)).
Tasks are named with `name`; a task gets its dependencies' results in
`inputs`, by name.

Task methods take the task's **id** (`task_id`, a UUID Gleitzeit assigns), not
its name. `get_workflow_tasks()` lists both.

## Connecting

```python
client = GleitzeitClient(
    api_url="http://localhost:8000",   # default
    api_key=None,                      # default: found like the CLI does
    timeout=30,                        # seconds per request
    pool_size=5,                       # connections
    retry_config={"max_retries": 5},   # merged with the defaults below
)
```

Use it as `async with GleitzeitClient() as client:` - it connects and closes
the connection pool itself (or call `await client.connect()` /
`await client.close()`; `await client.ensure_connected()` connects only if it
is not connected yet).

The API token is taken from `api_key=`, else `$GLEITZEIT_API_TOKEN`,
`auth.token` in `gleitzeit.yaml` or `~/.gleitzeit/api_token` - on the machine
running Gleitzeit nothing has to be passed ([authentication.md](authentication.md)).
The same lookup is public as `find_token()` (`from gleitzeit.client import
find_token`): it returns `(token, source)` and creates nothing. The token
authorises every API request; never log it, log `source`
([authentication.md](authentication.md#looking-the-token-up-in-your-own-program)).

**Reads** (GET, and the read-only batch lookups) that fail with a network
error, a timeout or a 5xx answer are retried with exponential backoff
(defaults: `max_retries: 3`, `initial_delay: 1.0`, `max_delay: 30.0`,
`exponential_base: 2`, `jitter: True`); a 429 waits for `Retry-After`.

Reads and writes are told apart by what a request does, not by its HTTP
verb: `export_run` and the batch lookups behind `list_workflows(full_data=True)`
and `list_tasks(full_data=True)` are POSTs that only read - they are retried
like any read, and with `max_retries: 1` their error is an ordinary error.

**Writes** - submit, replay (of a run or a task), add tasks, signals, cancel,
pause, resume, archive, and task or run retry and cancel - are sent **at most
once** (since 0.5.9):
the server may have acted on a request whose answer was lost or late, and a
second send would create a second run or deliver a signal twice. So a write
is not retried, a 429 is reported instead of waited out, and a redirect
(307/308) is not followed. When its outcome is unknown - no answer within the
timeout, the connection lost after sending, or a 5xx - the client raises
`OutcomeUnknownError` instead: check before repeating it.
`submit_workflow` chooses the run's id before sending (`.run_id` on the
error); `.checks` lists the commands that show what happened (for a submit
`gleitzeit workflow status <id> --api-url <url>`; for a replay, whose new id
the server chooses, `gleitzeit workflow list` and the source run's lineage;
for a write to a run, its status). A 409 for a taken run id is a conflict: it
proves neither that your earlier submission arrived nor that the run is the
same work. Submit and replay are not idempotent: a repeat creates another run.

The expensive reads - `get_workflow_report`, `get_workflow_history(verify=True)`,
`diff_runs`, `diff_task` - take minutes on runs of thousands of tasks; they
accept `timeout=` (seconds, default: the client's) and are **never retried**:
an abandoned request keeps the server computing, so a retry would add the
same work again. On the command line: `gleitzeit report`, `gleitzeit diff` and
`gleitzeit history --verify` take `--timeout` (also `GLEITZEIT_REQUEST_TIMEOUT`).

| Error | When |
|---|---|
| `gleitzeit.client.AuthenticationError` | 401: the token is missing or wrong |
| `gleitzeit.client.OutcomeUnknownError` | a write was sent once and its outcome is unknown (above); `.run_id`, `.checks`, `.status` (a 5xx) |
| `aiohttp.ClientResponseError` | any other 4xx (not retried), a 429 or 3xx answer to a write (nothing happened), or a 5xx to a read after the retries; `.status` is the code |
| `asyncio.TimeoutError` | a read got no answer within its timeout (after the retries; an expensive read: at once) |

These are request retries. Retries of a task in a workflow are set on the task
(`retry:`, [features/retries.md](features/retries.md)).

## Submitting

| Method | Returns |
|---|---|
| `submit_workflow(workflow, workflow_id=None, priority=None, metadata=None, labels=None)` | `WorkflowResponse`: `.workflow_id`, `.status` (`"submitted"`), `.message`, `.submitted_at` |
| `submit_workflows_batch(workflows, max_concurrent=5)` | a list of `WorkflowResponse`; each run's id is chosen before it is sent and kept on failure: `status="outcome_unknown"` (it may exist - check it) or `"failed"`, the error in `.message` |

`labels`: up to 10, kept with the run (e.g. `test` - lists can leave those
out: `exclude_label`); `GLEITZEIT_LABELS` (comma-separated) adds them to every
submission. The id is generated (`workflow-<uuid>`) unless you give one; an id that is
already used answers 409. Submitting only queues the definition - it is
validated right after. An invalid one (unknown field, duplicate name, a
`timeout` outside 1-3600) ends the run `failed` at once, the reason in
`get_workflow_status(...).error`. To check a definition first, use
`POST /workflows/validate` ([api.md](api.md)).

## Status, tasks, results

| Method | Returns |
|---|---|
| `get_workflow_status(workflow_id)` | `WorkflowStatus`: `.status`, `.error`, `.created_at`, `.updated_at`, `.completed_at`, `.progress` |
| `get_workflow(workflow_id)` | the raw answer of `GET /workflows/{id}` (`state`, ...) |
| `wait_for_workflow(workflow_id, timeout=None, poll_interval=2)` | the final `WorkflowStatus`; `TimeoutError` after `timeout` seconds |
| `list_workflows(limit=100, offset=0, status=None, full_data=False)` | run ids, newest first, live and archived; with `full_data=True` a dict per run |
| `get_workflow_tasks(workflow_id)` | a dict per task: `task_id`, `name`, `status`, `result`, `error`, times |
| `get_task_result(task_id)` | the task's result (also a large one stored as a blob); `None` if it has none, a 404 error if the task has not been started yet |
| `get_task(task_id)` | the task's stored state |
| `get_task_status(task_id)` | `TaskStatus`: `.status`, `.error`, `.started_at`, `.completed_at`, `.retry_count`, ... |
| `wait_for_task(task_id, workflow_id=None, timeout=None, poll_interval=2)` | the final `TaskStatus`; `TimeoutError` |
| `get_failed_tasks(workflow_id)` | a `TaskStatus` per failed task |
| `get_task_logs(task_id)`, `get_task_events(task_id)` | its log lines; its events |
| `get_task_dependencies(task_id, workflow_id)`, `get_task_dependents(task_id, workflow_id)` | task ids |
| `list_tasks(limit=100, offset=0, status=None, workflow_id=None, full_data=False)` | task ids, or dicts with `full_data=True` |

A run is active while it is `pending`, `submitted`, `loaded`, `running`,
`waiting` (for a signal), `scheduled` or `paused`, and ends `completed`,
`completed_with_skips` (a check skipped a branch), `completed_with_warnings`
(a loop reached its limit without meeting its `until`), `completed_with_failures`
(a join rule tolerated a failure), `failed` or `cancelled`. "Finished without
failure" is `status in ("completed", "completed_with_skips",
"completed_with_warnings")` - `gleitzeit.core.statuses.WORKFLOW_SUCCEEDED`. Several task
methods also accept `workflow_id=` (unused by the server).

## Cancelling

| Method | Does |
|---|---|
| `cancel_workflow(workflow_id)` | stops the run: running tasks are stopped, the rest is not started; ends `cancelled` |
| `cancel_workflows_batch(workflow_ids, max_concurrent=5)` | the same for several; an error per run is returned, not raised |
| `cancel_task(task_id)` | this task only; the run goes on, and its dependents follow their [join rules](patterns/join_rules.md) (cancelled too by default) |
| `pause_workflow(workflow_id, reason=None, by=None)` | no new task of the run starts; running tasks finish, timers and signals go on ([pause](features/pause.md)) |
| `resume_workflow(workflow_id, by=None)` | a paused run goes on (a failed one: `retry_workflow`) |

## Resume, replay, history

| Method | Does |
|---|---|
| `retry_workflow(workflow_id)` | resumes a failed run in place: its failed tasks run again, then what they blocked; completed tasks are kept. `retry_failed_tasks(workflow_id)` is the same |
| `retry_task(task_id)` | runs one failed task again (its run resumes; what it blocked follows once it succeeds) |
| `replay_workflow(workflow_id, from_task=None, workflow=None, version=None, reuse_items=False, require_reuse=None)` | a finished run again as a new linked run - from a task (by name) onwards, with a corrected definition, or from a version of its history (`version=N` or `"head"`); only what receives a different input runs again ([replay](features/replay.md)). `require_reuse`: names that must take the original's result - reused or refused, never run; sent only to the protected replay endpoint, so an unsupporting server creates nothing. Answers the groups `rerun`, `check`, `reused`. Returns `{"workflow_id": <new run>, "rerun": [...], "reused": [...], ...}` |
| `get_required_reuse(workflow_id)` | a replay with `require_reuse`: each name's outcome, `counts`, `satisfied` ([required reuse](features/replay.md#required-reuse)) |
| `replay_task(task_id, params=None)` | one task again as a new one-task run, with the input it had (`params` changes parts) |
| `get_task_attempts(task_id)` | every attempt (worker, times, status, error) and the input the task received |
| `get_lineage(workflow_id)` | where a run comes from and its replays |
| `add_tasks(workflow_id, tasks, author=None)` | adds tasks to a running workflow - a new version of its graph. Returns `{"version", "commit", "tasks": [{"name", "task_id"}], "warnings"}` |
| `get_workflow_history(workflow_id, verify=False)` | its versions (as submitted, then each commit); with `verify=True` `{"versions", "verified", "problems", "backup", "evidence"}` - `evidence`: the run's records against its seal ([evidence](features/evidence.md)) |
| `diff_runs(a, b, scope="outputs", ignore=None, only_changed=True, timeout=None)` | compare two runs task by task ([diff](features/diff.md)): `outcome` same / different / inconclusive, `roots`, `tasks` with their classification |
| `diff_task(a, b, key, timeout=None)` | one task's values in both runs and how they differ |
| `archive_workflow(workflow_id)` | archive one finished run now ([archive](features/archive.md)) |
| `archive_workflows(workflow_ids=None, finished_after=None, finished_before=None, older_than_hours=None, status=None, all_finished=False, dry_run=False, limit=100)` | archive finished runs now, by id or by finish time and status; `remaining` says how many are left for another call |
| `export_run(workflow_id, format="prov-json", profile="metadata", key=None, license=None, redaction=None)` | the run as W3C PROV or an RO-Crate (bytes) - profiles, your own key, the `redacted` profile's rules ([export](features/export.md)) |
| `get_workflow_graph(workflow_id, version=None)` | its tasks at a version (default: the latest) |
| `get_workflow_report(workflow_id, format="json", timeout=None)` | the run's report ([reports](features/reports.md)); `format="markdown"` as text |

The files of a run have no client method yet: `GET /workflows/{id}/files`,
`GET /files/{sha256}` ([api](api.md#files), [files](features/files.md)).

Details: [features/replay.md](features/replay.md),
[features/run_history.md](features/run_history.md).

## Signals

```python
await client.send_signal(workflow_id, "approve-post", payload={"approved": True}, sender="anna")
```

`send_signal(workflow_id, name, payload=None, sender=None)` delivers a signal
to a running workflow - for a `signal/wait` task (or `gz.approval`). If no
task waits for it yet, it is kept until one does. A finished run answers 409.
The CLI does the same: `gleitzeit signal send <workflow id> approve-post
--payload '{"approved": true}'`. See [features/signals.md](features/signals.md).

## Live events

Events come over a WebSocket (`/ws/events`, with the token). Each event is a
dict:

```python
{"type": "workflow_event", "event_type": "task:completed",
 "workflow_id": "workflow-...", "task_id": "72beb5fb-...", "timestamp": "...", "data": {...}}
```

Workflow events: `workflow:started`, `workflow:completed` (also for
`completed_with_skips` / `completed_with_warnings` / `completed_with_failures` -
see `data["status"]`),
`workflow:failed`, `workflow:cancelled`, `workflow:waiting_for_signal`, ...
Task events: `task:ready`, `task:started`, `task:completed`, `task:failed`,
`task:cancelled`, `task:skipped`, `task:blocked`, `task:waiting`,
`task:retry_scheduled`, ... A large result appears in events as a blob
reference (`{"$blob": ...}`); `get_task_result()` returns the value. The full
list: [features/events.md](features/events.md).

### Wait with callbacks

```python
async def run_and_follow(client, definition):
    workflow_id = (await client.submit_workflow(definition)).workflow_id
    listener = await client.wait_for_workflow_async(
        workflow_id,
        on_task_complete=lambda e: print("task done:", e["task_id"]),
        on_complete=lambda e: print("finished:", e["data"].get("status")),
        on_failure=lambda e: print("failed or cancelled:", e),
        timeout=600,
    )
    # ... other work; the callbacks run as events arrive ...
    await listener                     # returns when the run has ended
```

`wait_for_workflow_async(workflow_id, on_event=None, on_complete=None,
on_failure=None, on_task_complete=None, timeout=None)` starts listening in the
background and returns the `asyncio.Task`; `await` it to wait for the end.

- `on_complete` is called for `completed`, `completed_with_skips`,
  `completed_with_warnings` and `completed_with_failures`; `on_failure` for `failed` and `cancelled` - also
  when the run had already ended before you subscribed (the event then has
  `data["already_completed"]`).
- Callbacks are plain functions, called with the event dict - not awaited.
  Keep them short; hand longer work to a task.
- If the connection fails, `on_failure` gets `{"error": "..."}`. After
  `timeout` seconds it stops listening without a callback.

### Other ways to follow events

| Method | Does |
|---|---|
| `stream_workflow_events(workflow_ids=None, task_ids=None)` | an async iterator over events (all of them without filters); runs until you `break` |
| `wait_for_task_ws(task_id, workflow_id, on_complete=None, on_failure=None, timeout=None)` | waits until one task ends and returns that event: `on_complete` for `task:completed`, `on_failure` for `task:failed`, `task:cancelled`, `task:skipped`, `task:blocked` (also if it already ended); `TimeoutError` after `timeout` |
| `watch_multiple_workflows(workflow_ids, on_workflow_complete=None, on_all_complete=None, on_workflow_failed=None, timeout=None)` | follows several runs; returns `{"total", "completed", "failed", "timeout", "workflow_ids": {...}}` (counts, and the ids by outcome; `completed` includes `completed_with_skips` / `completed_with_failures`, `failed` includes `cancelled`) |
| `monitor_all_workflows(on_workflow_start=None, on_workflow_complete=None, on_task_event=None, duration=None)` | every event of every run for `duration` seconds; returns counts |
| `get_workflow_events_history(workflow_id, event_types=None, limit=100)` | a run's stored events, newest first (over HTTP, also for archived runs); `event_types=["task:completed"]` also matches the `task_completed` entries made from a task's state |
| `get_connection_stats()` | WebSocket connect time and ping latency |
| `unsubscribe(websocket, workflow_ids=None, task_ids=None)` | on a WebSocket you opened yourself (`/ws/events`): **replaces** its filters with these ids - despite its name, it subscribes to them; answers `{"type": "subscription_updated", "filters": [...]}` |

```python
async for event in client.stream_workflow_events(workflow_ids=[workflow_id]):
    print(event["event_type"], event.get("task_id"))
    if event["event_type"] in ("workflow:completed", "workflow:failed", "workflow:cancelled"):
        break
```

`stream_workflow_events` shows only what happens after it subscribed - check
`get_workflow_status()` first if the run may have ended already.
`watch_multiple_workflows` and `wait_for_task_ws` check the status themselves -
when they subscribe and whenever no event came for 5 seconds - so a run or task
that ended before, or without an event reaching them, is reported too (the
event then has `data["already_completed"]`).

## Monitoring

| Method | Returns |
|---|---|
| `health_check()` | `{"status", "components"}` (works without the token) |
| `get_system_health()` | `SystemHealth`: `.status`, `.redis_connected`, `.worker_count`, `.active_workflows`, `.active_tasks`, ... |
| `get_workers_status()` | a `WorkerStatus` per worker: `.worker_id`, `.worker_type`, `.status`, `.last_heartbeat`, `.tasks_processed` |
| `get_system_metrics()`, `get_workflow_metrics(time_range="1h")`, `get_task_metrics(time_range="1h")` | metrics dicts |
| `get_queue_depths()` | `{stream: pending messages}` |
| `get_redis_info()`, `get_resource_usage()`, `get_configuration()` | dicts |
| `get_error_logs(limit=100, offset=0, level="ERROR")` | recent error log entries |
| `trigger_health_check_all_workers()` | asks every worker for a health check |
| `check_api_version()` | the API's version |

## Without the client

Every method is one HTTP request; with `curl` or `requests` send the token as
`X-API-Key`:

```bash
TOKEN=$(gleitzeit token)
curl -X POST http://localhost:8000/workflows/submit \
  -H "X-API-Key: $TOKEN" -H "Content-Type: application/json" \
  -d '{"workflow": {"name": "hello", "tasks": [
        {"name": "greet", "type": "python", "params": {"code": "result = \"Hello\""}}]}}'
curl -H "X-API-Key: $TOKEN" http://localhost:8000/workflows/<workflow id>
```

All routes: [api.md](api.md). More client code:
[client.py](../examples/client.py), [audit_and_replay.py](../examples/audit_and_replay.py),
[batch_submission.py](../examples/batch_submission.py),
[websocket_progress.py](../examples/websocket_progress.py).
