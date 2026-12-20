# HTTP API

The REST API that the CLI, the Python client and the web UI use. It listens
on port 8000 by default; interactive documentation of every route is at
`/docs` (OpenAPI). From Python, use [GleitzeitClient](CLIENT_GUIDE.md) rather
than calling the routes yourself.

```bash
TOKEN=$(gleitzeit token)
curl -s -X POST http://localhost:8000/workflows/submit \
  -H "X-API-Key: $TOKEN" -H "Content-Type: application/json" \
  -d '{"workflow": {"name": "hello", "tasks": [
        {"name": "greet", "type": "python", "params": {"code": "result = \"hi\""}}]}}'
# {"workflow_id": "3b1c...", "status": "submitted", "message": "...", "submitted_at": "..."}

curl -s -H "X-API-Key: $TOKEN" http://localhost:8000/workflows/3b1c.../tasks
```

## Authentication

Every route needs the API token, sent as `X-API-Key: <token>` or
`Authorization: Bearer <token>`; without it the answer is 401. Exceptions:
`/`, `/docs`, `GET /health/`, `GET /health/ready` and `GET /health/live`. The
WebSocket `/ws/events` checks the same headers before it accepts the
connection. Where the token comes from: [authentication.md](authentication.md).

Errors are JSON `{"detail": ...}` with the usual status codes: 404 unknown run
or task, 409 the run is finished or archived (or the id is taken), 400 or 422
invalid input.

## Workflows

Runs are addressed by their run id (`workflow_id`). Routes that read a run fall
back to the [archive](features/archive.md) when it is no longer in Redis; their
answer then has `"archived": true`.

| Method and path | What it does |
|---|---|
| `POST /workflows/submit` | Submit a workflow. Body: `workflow` (the definition, see [workflows.md](workflows.md)), optional `workflow_id` (409 if it is used, live or archived), optional `metadata`, optional `labels` (up to 10, e.g. `["test"]` - kept with the run, in the run list and the report, inherited by replays; the client adds those in `GLEITZEIT_LABELS`). Answers `workflow_id`, `status: submitted`. The definition is validated by the loader afterwards; an invalid one ends the run `failed`. |
| `POST /workflows/validate` | Validate a definition without running it. Body: `{"workflow": {...}}`. Answers `valid`, `errors`, `warnings` (and a `summary` when valid). |
| `GET /workflows/list` | Runs, newest first, live and archived. Query: `limit` (max 1000, default 100), `offset`, `status`, `exclude_label` (repeatable: runs with that label left out before paging). Answers `workflows`, `workflow_ids`, `total`. |
| `POST /workflows/` | Several runs by id. Body: `{"workflow_ids": [...]}` (at most 100). |
| `GET /workflows/{id}` | A run: `state` (status, counters, times) and `data` (the definition). |
| `GET /workflows/{id}/tasks` | All tasks of a run with their state (`task_id`, `name`, `status`, `result`, `error`, ...). Tasks not dispatched yet appear as `pending`. |
| `GET /workflows/{id}/tasks/{task}/dependencies` | What a task depends on (the task by name or id). |
| `GET /workflows/{id}/tasks/{task}/dependents` | What depends on a task (by name or id). |
| `POST /workflows/{id}/tasks` | Add tasks to a running, waiting or scheduled run. Body: `tasks` (as in a definition), `author`. Answers `version`, `commit`, `tasks` (`name`, `task_id`), `warnings`; 422 with `errors` if invalid, 409 if the run is finished. See [features/run_history.md](features/run_history.md). |
| `POST /workflows/{id}/signals/{name}` | Send a signal. Body: `payload` (object), `sender`. Answers `waiting_tasks` and a `message`; 409 for a finished run, 422 for a bad name. See [features/signals.md](features/signals.md). |
| `GET /workflows/{id}/result` | The run's result in full (the report shows a preview above 64 KB): `from`, `reference`, `available`, `value` (or `reason` / `missing`). `?raw=true`: only the value - a text as text, anything else as JSON - to open or save. `?preview=N` (at most 2000 characters): its beginning instead of the value - `preview`, `size`, `kind` (`text` / `json`), `cut` |
| `GET /workflows/{id}/agents` | The run's agents, derived from what it recorded ([agents](features/agents.md)): model tasks, agent programs, named tasks - model, prompt / messages, answer, tokens, tool calls, where, used by; `loops` round by round; `changes` (tasks added while it ran). `?summary=true`: without texts |
| `GET /workflows/{id}/report` | The run's report: result, outcome, tasks, history, definition (live or archived). `?format=markdown` as Markdown - [reports](features/reports.md) |
| `GET /workflows/{id}/history` | The run's versions (v0 and each commit). `?verify=true` adds `verified`, `problems`, `backup` and `evidence` (the run's records against its seal - [features/evidence.md](features/evidence.md)); `&deep=true` also re-hashes every value and file. |
| `GET /workflows/{id}/graph` | The graph at a version (`?version=N`, default the latest): tasks with `depends_on`, `join`, `map`, `scope`, `origin`, `version`. |
| `GET /workflows/{id}/events` | The run's events, newest first. Query: `limit` (default 100), `event_types` (comma-separated; `task:completed` and `task_completed` both match). See [features/events.md](features/events.md). |
| `GET /workflows/{a}/diff/{b}` | Compare two runs task by task (`scope`, `ignore`, `only`) - [features/diff.md](features/diff.md). |
| `GET /workflows/{a}/diff/{b}/tasks/{name}` | One task's values in both runs and how they differ. |
| `GET /workflows/{id}/export` | The run as W3C PROV or a Workflow Run RO-Crate (`format`: `prov-json`, `prov-n`, `prov-jsonld`, `prov-o`, `ro-crate`; `profile`: `metadata`, `full`; `license` for a crate) - [features/export.md](features/export.md). |
| `POST /workflows/{id}/export` | As GET, with `key` (base64, your own - never in a URL) and `redaction` (the `redacted` profile's rules) in the body. 422 for bad rules, `redacted` without rules, or a key under 16 bytes. |
| `GET /workflows/{id}/lineage` | Where the run comes from (`ancestors`), its `replays`, and `changes` of a replay. |
| `POST /workflows/{id}/replay` | Replay a finished run as a new linked run. Body (all optional): `from_task`, `workflow` (a corrected definition), `version` (a number or `"head"`: start from that version of the run's history), `reuse_items`. `require_reuse` is refused here (422): it is taken only by the protected endpoint below. Answers the new `workflow_id` and the groups `rerun`, `check`, `reused`. See [features/replay.md](features/replay.md). |
| `POST /workflows/{id}/replay/protected` | A replay with required reuse: the same body, `require_reuse` required - names that must take the original's result, reused or refused before a handler, never run. 422 with each refused name and its reason, 409 / 503 for the workers; nothing is submitted then. The answer confirms the names. An older server has no such endpoint. See [features/replay.md](features/replay.md#required-reuse). |
| `GET /workflows/{id}/required-reuse` | A replay with `require_reuse`: each name's outcome (`reused`, `refused` with its reason, `skipped`, `blocked`, `cancelled`, `not reached`, `pending`, `ran`), `counts`, `satisfied`. 404 for any other run; 409 when the stored requirement cannot be verified or a refused task is not among its names. Live or archived. |
| `POST /workflows/{id}/retry` | Resume a failed run in place: its failed tasks run again, then the tasks they blocked. Answers `retried_tasks`. |
| `POST /workflows/{id}/cancel` | Cancel a run and all its open tasks; running tasks are stopped. Each cancelled task gets a `task:cancelled` event. 409 if it is finished. |
| `POST /workflows/{id}/pause` | Pause a running run: no new task starts until it is resumed; running tasks finish, timers and signals go on ([pause](features/pause.md)). Body (optional): `by`, `reason`. Answers `changed` (false: paused already). 409 if it has not started or is finished. |
| `POST /workflows/{id}/resume` | Resume a paused run: what became ready meanwhile starts. Body (optional): `by`. Answers `parked_tasks_sent`. 409 if it is not paused. (A failed run: `/retry`.) |
| `POST /workflows/archive` | Archive finished runs now. Body: `workflow_ids`, or `finished_after` / `finished_before` (ISO 8601; no zone: UTC), `older_than_hours`, `status`, `all_finished`; `dry_run`, `limit` (default 100, max 1000). Answers `selected`, `archived`, `skipped` (with why - e.g. not matching its seal), `failed`, `remaining`. See [features/archive.md](features/archive.md). |
| `POST /workflows/{id}/archive` | Archive one finished run now. 409 with the reason if it is not archived (running, or not matching its seal), 404 if unknown. |
| `DELETE /workflows/{id}` | Delete a run and all its keys from Redis. An archived copy is not touched. Cannot be undone. |

## Tasks

Tasks are addressed by their internal `task_id` (from
`GET /workflows/{id}/tasks`), not by name.

| Method and path | What it does |
|---|---|
| `GET /tasks/list` | Tasks of the newest runs, or of one run. Query: `limit` (max 1000), `offset`, `status`, `workflow_id`, `exclude_label` (repeatable: leave out runs with that label), `agents` (`true`: only agent tasks, each with `agent`: via, model, tokens). Each task with its run's `labels`, `executed_at`, `finished_at`, `duration_s`. Answers `tasks`, `more`. |
| `POST /tasks/` | Several tasks by id. Body: `{"task_ids": [...]}`. |
| `GET /tasks/{id}` | A task's `state` and its `workflow_id`. |
| `GET /tasks/{id}/result` | The result as its real value (large results stored as blobs are read). |
| `GET /tasks/{id}/agent` | One agent, as on the run's Agents tab ([agents](features/agents.md)); 404 if the task is not an agent by the rules |
| `GET /tasks/{id}/definition` | The task as defined - its node in the run graph: parameters as written (not resolved), `dependencies`, retry, timeout; for a map or loop instance its `scope`. |
| `GET /tasks/{id}/attempts` | Every attempt (start, end, worker, status, error) and the reconstructed `input`. |
| `GET /tasks/{id}/events` | The task's events, oldest first. |
| `GET /tasks/{id}/logs` | Log entries of the run that name this task. |
| `POST /tasks/{id}/retry` | Re-run a failed task; resumes its run. |
| `POST /tasks/{id}/replay` | Run one task alone, as a new one-task run, with its recorded input. Body: `params` (merged over the input), optional. |
| `POST /tasks/{id}/cancel` | Cancel this task only; the run continues and its dependents follow their [join rules](patterns/join_rules.md). Recorded as a `task:cancelled` event. 409 if the task or run is finished. |

## Workers and system

| Method and path | What it does |
|---|---|
| `GET /workers/` | Registered workers: `worker_id`, `worker_type`, `host`, `pid`, `shards`, `started_at`, `state` (`running`, `stopping`, or `frozen`: stopped by a signal - also listed after its entry expired), `frozen_task_processes` (PIDs of its stopped task processes). |
| `GET /workers/{worker_id}` | One worker by exact id. |
| `POST /system/workers/{worker_id}/stop` | Stop one worker cleanly; `serve` does not restart it. Query: `reason`. A short id (`timer-0`) works while only one machine has it. The API and UI cannot be stopped this way. |
| `POST /system/workers/{worker_id}/restart` | Restart one worker (`serve` starts it again). |
| `POST /system/workers/{worker_id}/reload` | Make one worker reload its configuration. |
| `POST /system/workers/health-check` | Ask all workers for a health check. |
| `GET /system/workers` | Registered workers (as above). |
| `GET /system/features` | The optional features this API holds to, e.g. `replay.require_reuse`. An older server answers 404. |
| `GET /system/status` | Overall status. |
| `GET /system/metrics` | Run and task counts, worker and queue figures, `history_backup` (commits waiting for backup). |
| `GET /system/metrics/workflows`, `GET /system/metrics/tasks` | Counts by status (and by task type). |
| `GET /system/queues` | `queues`: every work stream's length over all shards (processed entries are kept for a day). `groups`: per stream and consumer group, `lag` (entries waiting for a worker), `pending` (delivered, not acknowledged), `oldest_pending_s`. |
| `GET /system/redis` | Redis's health: `now` (a live sample: latency, memory, clients, persistence, the queues), `conditions` active now, `monitor` (running, last sample), `history` of the last `hours` (default 48). See [features/monitoring.md](features/monitoring.md). |
| `GET /system/redis/info` | Redis server information. |
| `GET /metrics` | Prometheus text format: Redis, the queues, runs by status, workers, log lines, active conditions ([monitoring](features/monitoring.md)). |
| `GET /system/resources` | CPU, memory and disk of the API host. |
| `GET /system/config` | The configuration, without secrets. |
| `GET /system/overview` | Reachable: Redis (where), the archive (folder or S3: endpoint, bucket - no keys), the Ollama endpoint and its models; the version |
| `GET /system/storage` | Redis (version, memory, keys, clients, persistence) and the archive (where, reachable, runs in Redis / archived, manifests, blobs and run-history objects - count and size, at most 100,000 counted -, retention, backup lag) |
| `GET /system/logs` | Log entries of one level (`level`: DEBUG, INFO, WARNING, ERROR), newest first; `workflow_id`, `component`, `limit`, `offset`, `start_time` / `end_time` (ms). `exclude_label` (repeatable): entries of runs with that label left out, on the server (`next_offset`: where older ones go on). Every entry with its run's `workflow_name` |
| `GET /system/logs/errors` | Error logs (same filters). |
| `GET /system/logs/workflow/{workflow_id}` | Logs of one run (`level`, `limit`, `offset`). |
| `GET /system/logs/component/{component}` | Logs of one component. |
| `GET /system/logs/stats` | Log counts. |
| `GET /metrics` | Prometheus text format (log counts by level). |

## Files

| Route | |
|---|---|
| `GET /workflows/{workflow_id}/files` | The files a run's tasks produced: each with `task`, `name`, `sha256`, `size`, `mime` and `read_by` (the tasks that read it). Answers `files`, `count`, `bytes`. |
| `GET /files` | The files of the newest runs, newest first - live and archived. Query: `limit` (max 1000), `offset`, `exclude_label` (repeatable). Answers `files`, `more`. |
| `GET /files/{sha256}` | A file's bytes, by its hash (`sha256:<hex>`). Query: `name` (gives the type and the file name), `download` (`true`: as an attachment). 404 if not stored. |

How files are written, read and stored: [features/files.md](features/files.md).

## Live events

`/ws/events` is a WebSocket that pushes events as they happen (send the token
header when connecting). After connecting, send
`{"action": "subscribe", "workflow_ids": [...], "task_ids": [...]}` to receive
only those; `{"action": "ping"}` is answered with `pong`. Messages look like
`{"type": "workflow_event", "workflow_id": ..., "task_id": ..., "event_type":
"task:completed", "timestamp": ..., "data": {...}}`. The client wraps this as
`client.stream_workflow_events(...)` - see [CLIENT_GUIDE.md](CLIENT_GUIDE.md).

## Health

| Method and path | Token | What it does |
|---|---|---|
| `GET /health/` | no | Basic health (Redis reachable). |
| `GET /health/ready` | no | Readiness probe: 200 `{"ready": true}`, or 503 `{"ready": false}` when Redis does not answer. |
| `GET /health/live` | no | Liveness probe. |
| `GET /health/detailed` | yes | Detailed health of Redis, workers and streams. |
