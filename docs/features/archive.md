# Archive

> **Retention is not erasure (0.5.9).** `archive.keep_in_archive_days` no
> longer deletes anything: a run archived longer ago is *retired* - hidden and
> refused - and its content stays in the archive. Nothing is deleted from the
> archive in 0.5.9; it only grows. See [Retention](#retention-retirement-not-erasure).

Redis holds what is running and what finished recently. Finished runs then move
into an **archive** - an object store - and stay readable, auditable and
replayable there. Redis stays small and its cost bounded; the history is kept.

## What happens

The `ArchiveWorker` runs every `archive.interval_seconds`. Every `gleitzeit
serve` starts one (also with `--workers-only`); several are safe - each run is
archived by one of them, under a fenced lease. Each pass:

1. **Complete interrupted archiving**: runs an archiver committed and did not
   finish (it died, was paused, lost Redis) are published and purged now.
2. **Archive runs** that finished longer ago than `keep_in_redis_days`
   (`completed` - also used for `completed_with_skips` and
   `completed_with_failures` - or `failed`, also used for `cancelled`) through
   the [archive protocol](#the-archive-protocol-059) below. If anything fails
   before the commit, the run simply stays in Redis and is tried again.
3. **Trim the work streams** (`task:ready`, `task:completed`, `task:failed`, ...,
   `objects:outbox` - the queue of the history backup): entries older
   than `keep_stream_entries_days`, but only up to the oldest entry any consumer
   group still needs (pending or not yet delivered) - no message is lost.
4. **Retention and a report** once a day: runs archived longer ago than
   `keep_in_archive_days` are **retired** (0 = never) - see
   [Retention](#retention-retirement-not-erasure). Then garbage collection
   **reports** what nothing refers to any more (manifests, blobs, history
   objects) in `gc/report.json` - it deletes nothing. A pass that cannot read
   Redis reports nothing.

Finished runs are found through the index `{shard:N}:workflows:finished`
(sorted by finish time) - no keyspace scan. Runs from before the index existed
are added once when the worker starts.

## Archiving now

Runs can also be archived before their `keep_in_redis_days` are over - after a
large batch of runs, for example, to free Redis at once. The same steps as the
worker (the archive protocol below); only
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

## The archive protocol (0.5.9)

A run leaves Redis only through one fenced, atomic decision - and an archiver
that has lost its ownership can neither make that decision nor delete
anything, even when it resumes later (a paused VM, a long garbage collection,
a network partition). `core/archive_protocol.py`:

| Phase | What happens |
|---|---|
| acquire | a lease (`lease_seconds`) and a **fencing token** - a counter per run that only increases; renewed every third of the lease while the archiver holds it. A **hard deadline** `max_archive_seconds` after acquisition is recorded from Redis' clock (`TIME`); renewal never extends past it |
| check | sealed and deep-verified ([evidence](#evidence)) |
| stage | blobs (re-hashed), history objects, seals, task index; the **manifest under its own digest** (`manifests/sha256/<hex>.json`) - content-addressed, so a second archiver of the same run state writes the same bytes, and a stale one can leave an unused manifest but never change one |
| **commit** | one Lua script on the run's hash slot: still the holder, the fence still current, **before the deadline** (by Redis' clock - an archiver that slept past it is refused, whatever its own clock says), the run finished with the finish generation that was checked, no resume requested, not committed yet - then the transition to archived (the run's state records fence and manifest digest) is the first write; what follows is derived from it and repaired by recovery |
| publish | the run's **pointer** `archived/<id>.json`, created **once** (create-only) from the committed digest and read back. The same digest: done (or a repeat). Another: an integrity error - nothing is deleted, an administrator decides |
| purge | only for a committed run whose pointer and manifest read back and match, **and whose every dependency is in the archive** - each blob (re-hashed), history object, seal and file the manifest names. Missing content is restored only from Redis and only when it is exactly the committed content (by digest); a seal in the archive that differs is never overwritten. Anything still missing: the run **stays in Redis**, an error is logged, its state records `archive_problem`, and `gleitzeit doctor` lists it. The committed manifest is never changed. Idempotent - any worker repeats it after an interruption; the run's state goes last |

A resume (`retry_workflow`) is decided in one script too: refused while an
archiver holds the run or after it was committed, and it starts a new finish
generation - an archiver that checked the old one cannot commit.

**Writes after archiving.** Every write to a run - a late task result, a
failure or its retry, a timer, a signal, an attempt record, a seal, an event,
a log line, the DependencyWorker's and the loader's bookkeeping - checks in the
same script that the run's state exists and is not committed to the archive
(`core/run_guard.py`). After the commit nothing of the run changes; after the
purge nothing of it is created again. A refused write is logged and counted
(`{shard:0}:runs:late_writes`). Eligible states: any run that exists and is
not archived, unless a write says more (a status change only from the status
it read, a resume only of a failed run, a task completion only of a task not
completed or cancelled). Only creating a run (its claim) makes its state.

**After a crash.** At any point, a later pass (or `recover`) completes a
committed run, and an uncommitted one is archived again from the start. Tests
crash after every phase, during the purge, during the commit script, and from
an empty Redis (`tests/test_archive_protocol.py`, `tests/test_run_guard.py`),
and fail every multi-write script after each of its writes
(`tests/test_fault_injection*.py`; Lua scripts are not rolled back by Redis).

**Not covered**: Redis failover with asynchronous replication - a promoted
replica can miss the latest lease, fence or commit; see
[guarantees](../guarantees.md#not-guaranteed).

## Retention: retirement, not erasure

| `keep_in_archive_days` | before 0.5.9 | 0.5.9 |
|---|---|---|
| `0` (default) | keep forever | keep forever |
| `N` | runs archived more than N days ago were **deleted** from the archive (pointer, manifest, then unreferenced blobs and objects) | runs archived more than N days ago are **retired**: hidden and refused - **their content stays** |

Retiring a run: its retired marker is created and read back (it names the
run's manifest), then its pointer and lookup records go; manifests, blobs,
history objects, seals and files stay. A retired run is:

- **hidden** from lists and counts;
- **refused** by the API (404 for its records, replay of it, a new run with its id);
- **kept** - its content is in the archive, unchanged;
- **inspectable by an administrator**: `gleitzeit retired show <id> [--manifest]`.

The marker decides: a run with a marker is retired even if its pointer is
still there (a retention interrupted part way is completed by the next pass).
Without the retired-id keys a marker cannot be checked, and access fails
closed (503).

**Not erasure.** Retention does not remove personal data or anything else
from the archive. To erase content, remove the archive's storage (the folder
or the bucket) - there is no selective erasure in 0.5.9. `gleitzeit serve`
and `gleitzeit doctor` warn when `keep_in_archive_days` is set.

**Storage grows.** Nothing is deleted from the archive in 0.5.9: every
archived run's manifest, blobs, objects, seals and files stay, retired or not.
Plan the storage for it. `gleitzeit doctor` shows the archive's size by kind,
and so does System -> Storage in the UI (`GET /system/storage`).
Garbage collection only reports what nothing refers to (`gc/report.json`).

## A run id is never used again

A run id names a run for good (exports, replays, papers). It is visible in at
least one record at every moment: the run's state in Redis, then its archive
pointer, then - after archive retention, or `DELETE /workflows/{id}` - a
**retired marker**. Each is created and read back before the one before it
goes. A chosen `workflow_id` is checked in that order and then claimed
atomically; two submissions of one id: one wins.

Retired markers (`retired/<key id>/<digest>.json`) hold a keyed digest of the
id (HMAC-SHA256), not the id - a chosen id can identify someone. That is
pseudonymisation, not anonymisation: whoever holds the key can test candidate
ids against the markers. The keys are in `archive.retired_id_keys` (default
`~/.gleitzeit/retired-id-keys.json`, mode 0600, created with the first marker;
`GLEITZEIT_RETIRED_ID_KEYS` overrides); every API process needs the same
file. `gleitzeit retired rotate-key` adds a key - the old ones are kept and
still checked (the plain ids are gone, nothing can be re-keyed). Without the
key of a key id the archive has markers for, a chosen id cannot be checked and
is refused (503); generated ids need no check. `gleitzeit retired remove
<id> --reason ...` makes an id usable again - recorded in the archive
(`audit/retired-removed/`); an old export naming it can then be confused with a
new run.

## Layout (like git objects)

```
manifests/sha256/<hex>.json      run manifest, by its digest (0.5.9): state,
                                 definition, every task (status, result or blob
                                 reference, attempts, reused_from), events,
                                 lineage, seals - written once, never changed
archived/<workflow id>.json      the run's pointer (0.5.9): its manifest's digest,
                                 finish generation, fence, archived_at - created once
runs/<workflow id>.json          a manifest written before 0.5.9 (read as before)
retired/<key id>/<digest>.json   a retired run id (keyed digest), retired/keys/<key id>
audit/retired-removed/...        administrative removals of retired ids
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
endpoints below. Everything needed to read and verify an archived run is in
the archive - it is readable after Redis is gone entirely
(`archive.archived_ids()`, `get_run`, `evidence.verify(..., live=None)`).

**Archives from earlier versions** (`runs/<id>.json`) are read and verified
as they were written; nothing rewrites them, and their run ids are taken.
Tests use archives made by the released 0.5.6 and 0.5.8
(`tests/fixtures/archives`).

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
| `s3` | an S3-compatible store with **conditional writes** (below) | `pip install 'gleitzeit[s3]'`, endpoint + bucket + credentials |

**Create-only writes.** The archive's own records (pointers, retired markers)
are written only if absent: exclusive create on the filesystem, `PUT` with
`If-None-Match: *` on S3. Before archiving, Gleitzeit checks the store once (a
second create of one key must be refused and keep the first content); a store
that overwrites is **refused** for archiving - its runs stay in Redis, an
error is logged - never silently overwritten. Checked for 0.5.9:

| Store | Create-only | State |
|---|---|---|
| filesystem | yes | **verified** |
| RustFS 1.0.6 | yes | **verified** (`tests/test_archive_s3_protocol.py`) |
| Garage v1.1.0, v2.1.0 | **no** (overwrites) | **unsupported** - archiving is refused |
| AWS S3, MinIO | documented by their vendors; not tested here | **unverified** - the check at startup decides |

On an unsupported store `gleitzeit serve` and `gleitzeit doctor` report a
problem: finished runs **stay in Redis**, so Redis memory grows with them.
Plan Redis memory for that (set `maxmemory` with the `noeviction` policy -
evicting would lose runs - and keep persistence on), or move the archive to a
verified store.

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
  lease_seconds: 300               # an archiver's lease, renewed every third of it
  max_archive_seconds: 1800        # the longest it may work on one run
  gc_grace_seconds: 3600           # accepted, unused in 0.5.9 (garbage collection deletes nothing)
  retired_id_keys: ~/.gleitzeit/retired-id-keys.json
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
