# Archive

Redis holds what is running and what finished recently. Finished runs then move
into an **archive** - an object store - and stay readable, auditable and
replayable there. Redis stays small and its cost bounded; the history is kept.

## What happens

The `ArchiveWorker` runs every `archive.interval_seconds`. Every `gleitzeit
serve` starts one (also with `--workers-only`); several are safe - each run is
archived under a lock by one of them. Each pass:

1. **Archive runs** that finished longer ago than `keep_in_redis_days`
   (`completed` - also used for `completed_with_skips`,
   `completed_with_warnings` and `completed_with_failures` - or `failed`, also
   used for `cancelled`). For each run it
   writes the large values (blobs) and an immutable **run manifest**, reads the
   manifest back, and only then removes every key of the run from Redis
   (`core/archive.delete_run` - also used by `DELETE /workflows/{id}`). If
   anything fails, the run simply stays in Redis and is tried again.
2. **Trim the work streams** (`task:ready`, `task:completed`, `task:failed`, ...,
   `objects:outbox` - the queue of the history backup): entries older
   than `keep_stream_entries_days`, but only up to the oldest entry any consumer
   group still needs (pending or not yet delivered) - no message is lost.
3. **Clean up the archive** once a day: manifests older than
   `keep_in_archive_days` are removed (0 = keep forever), then blobs and
   history objects no remaining manifest or live run refers to (mark and sweep).
   In two passes: a pass records what is unreferenced (`gc/pending.json` in
   the archive), the next (a day later, at least an hour) deletes what is still
   unreferenced - so the data of a run being archived at that moment (written
   before its manifest) is never deleted. Files of runs (`files/`) are not
   cleaned up - they stay when their runs are removed.

Finished runs are found through the index `{shard:N}:workflows:finished`
(sorted by finish time) - no keyspace scan. Runs from before the index existed
are added once when the worker starts.

## Archiving now

Runs can also be archived before their `keep_in_redis_days` are over - after a
large batch of runs, for example, to free Redis at once. The same steps as the
worker (write, read back, then remove from Redis; under the run's lock); only
finished runs, a running one is skipped with its reason.

```
gleitzeit workflow archive workflow-1234 workflow-5678
gleitzeit workflow archive --finished-after 2026-12-09T01:55 --finished-before 2026-12-09T04:40
gleitzeit workflow archive --older-than 2d --status completed --dry-run
gleitzeit workflow archive --all
```

Times on the command line are local time. Through the API:
`POST /workflows/{id}/archive` (one run) and `POST /workflows/archive` with
`workflow_ids`, or `finished_after` / `finished_before` (ISO 8601, no zone:
UTC) / `older_than_hours` / `status`, or `all_finished`; `dry_run`; at most
`limit` (100) runs per call - `remaining` says how many are left. In Python:
`client.archive_workflow(id)`, `client.archive_workflows(...)`; on the server
`core.archive.archive_now(redis, archive, ids)` and `finished_runs(...)`.

## Layout (like git objects)

```
runs/<workflow id>.json          run manifest: state, definition, every task
                                 (status, result or blob reference, attempts,
                                 reused_from), events, lineage (replay_of, plan,
                                 replays at archive time)
blobs/sha256/<ab>/<rest>         large values, content-addressed: stored once
                                 across all runs
tasks/<task id>                  which run a task belongs to
lineage/<workflow id>/<replay>   replays started after the run was archived
objects/sha256/<ab>/<rest>       run history: definitions, nodes, commits
files/sha256/<ab>/<rest>         files of runs, content-addressed (features/files.md)
refs/runs/<workflow id>.json     a run's latest backed-up commit
```

`objects/` and `refs/` are the backup of the run history, written while the
run is still running - see [run_history.md](run_history.md#backup-and-verification).
`/system/metrics` -> `history_backup` shows how many commits wait for backup.

Manifests are never changed after they are written. There is no separate API
or CLI to browse the archive: archived runs are read through the normal
endpoints below.

## Evidence

A run is archived only **sealed and verified** - its evidence seal
([evidence.md](evidence.md)) checked deep (every value and file re-hashed)
just before; a run that does not match its seal stays in Redis, marked
`mismatch`. The archive keeps each seal (`seals/<run>/<version>.json`,
written once) and, for a run that was reopened, the sealed state before it
(`seals/<run>/<version>/manifest.json`).

## Reading archived runs

Everything falls back to the archive when a run is no longer in Redis:
`GET /workflows/{id}`, `/workflows/{id}/tasks`, `/workflows/{id}/events`,
`/workflows/{id}/lineage`, `GET /tasks/{id}`, `/tasks/{id}/result`,
`/tasks/{id}/attempts` (with the input reconstructed from the manifest), and the
web UI pages built on them. Responses carry `"archived": true`.

Blob references (`{"$blob": ..., "run": ...}`) are read from Redis first, then
from the archive - so a replay that reuses a result of an archived run works.

Replays of archived runs work like replays of live ones
(`POST /workflows/{id}/replay`, `POST /tasks/{id}/replay`); reused results are
taken from the manifest. The archived original is not changed - the new replay
is recorded as a `lineage/` marker instead.

The workflow and task lists (`/workflows/list`, `/tasks/list`, the UI pages)
show live and archived runs together, newest first; archived entries carry
`"archived": true` (a badge in the UI). They read only the requested page:
`{shard:N}:workflows:by_time` orders live runs, and archiving leaves a small
summary per run in Redis (`{shard:N}:archive:runs`, `...:archive:summaries`,
`{shard:0}:archive:counts` - a few hundred bytes per run, removed with the
run when `keep_in_archive_days` expires). Metrics count live runs and these
counters - no keyspace scan.

## Backends

| `archive.backend` | Where | Setup |
|---|---|---|
| `filesystem` (default) | `archive.path` (default `~/.gleitzeit/archive`) | none |
| `s3` | any S3-compatible store: RustFS, MinIO, AWS S3, Garage | `pip install 'gleitzeit[s3]'`, endpoint + bucket + credentials |

S3 credentials come from `GLEITZEIT_S3_ACCESS_KEY` / `GLEITZEIT_S3_SECRET_KEY`
or `archive.s3.access_key` / `archive.s3.secret_key` (the environment wins;
endpoint and bucket can also be set with `GLEITZEIT_S3_ENDPOINT` /
`GLEITZEIT_S3_BUCKET`). `GLEITZEIT_ARCHIVE_BACKEND` overrides
`archive.backend`, `GLEITZEIT_ARCHIVE_PATH` overrides `archive.path` (a
variable set to an empty string counts as not set). The bucket is created if it does not exist. With
several machines, every machine running Gleitzeit must reach the same archive -
use S3 (or a shared directory).

The Docker setup runs RustFS as the archive (see [deployment.md](../deployment.md)).

## Configuration

```yaml
archive:
  enabled: true
  backend: filesystem              # filesystem | s3
  path: ~/.gleitzeit/archive
  s3:
    endpoint: http://localhost:9000
    bucket: gleitzeit
    region: us-east-1
  keep_in_redis_days:
    completed: 7
    failed: 30                     # failed and cancelled runs
  keep_in_archive_days: 0          # 0 = keep forever
  keep_task_summaries_days: 30     # 0 = keep forever
  keep_run_summaries_days: 365     # 0 = keep forever
  keep_stream_entries_days: 1
  interval_seconds: 60
```

### What an archived run keeps in Redis

For lists and metrics an archived run leaves a summary in Redis: the run
(name, status, times, labels, checks - about 400 bytes) and, per task, its id,
key, type, status and times (about 230 bytes each; for the task, file and
agent lists). Both have a lifetime, so Redis does not grow with the archive:

- after `keep_task_summaries_days` the per-task part is dropped - the task
  counts stay; the task and file lists then read the run's tasks from its
  manifest in the archive (slower, rarely reached: the lists page newest
  first);
- after `keep_run_summaries_days` the summary is dropped - the run is no
  longer in run lists but stays readable by its id (API, UI, replay); the
  metrics' counts of archived runs and tasks keep it.

Each pass of the ArchiveWorker does this (`core/run_index.trim_summaries`).

With `enabled: false` finished runs stay in Redis forever (the streams are still
trimmed).
