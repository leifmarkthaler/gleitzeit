# Command line

Every `gleitzeit` command with its options. `gleitzeit <command> --help`
prints the same, and `gleitzeit --version` the installed version.

```bash
gleitzeit serve                                  # start everything on this machine
gleitzeit submit --show-result my_workflow.yaml  # run a workflow, print its result
gleitzeit workflow list                          # recent runs
```

Commands that talk to the API (`submit`, `workflow ...`, `signal send`) take
`--api-url` (default `http://127.0.0.1:8000`, or `GLEITZEIT_API_URL`) and send
the API token they find the same way the server does - see
[authentication.md](authentication.md). Commands that talk to Redis directly
take a Redis URL: `serve`, `stop` and `ps` have their own
`--redis-url` (or `REDIS_URL`); `worker ...` uses the global option,
`gleitzeit --redis-url redis://redis-host:6379 worker list` (also `REDIS_URL`;
default `redis://localhost:6379`).

## Services

### serve

Starts the API, the web UI and all workers on this machine and supervises them
(a crashed worker is restarted). Runs until Ctrl+C or SIGTERM, then stops
everything; a second Ctrl+C kills at once.

```bash
gleitzeit serve
gleitzeit serve --workers-only --redis-url redis://redis-host:6379
```

| Option | |
|---|---|
| `-c, --config-file FILE` | configuration file (default `./gleitzeit.yaml`, else the packaged default) - see [configuration.md](configuration.md) |
| `--config-url URL` | download the configuration from an http(s) URL instead (also `CONFIG_URL`) |
| `--api-host`, `--api-port` | where the API listens (default: `host` / `port` under `extra` of the `api` worker in the configuration file, else `0.0.0.0:8000`) |
| `--ui-host`, `--ui-port` | where the UI listens (default: the same for the `ui` worker, else `0.0.0.0:8004`) |
| `--no-ui` | no web UI |
| `--api-only` | only API and UI, no workers |
| `--workers-only` | only workers, no API and UI (further machines, see [deployment.md](deployment.md)) |
| `--redis-url URL` | Redis (also `REDIS_URL`; default `redis://localhost:6379`) |
| `--restart` | stop the Gleitzeit services already running on this machine first |
| `--port-offset N` | add N to the API and UI ports (to the ones given or configured) |
| `--log-level [debug\|info\|warning\|error]` | log level of `serve` itself |

At start `serve` checks that Redis is reachable and reports how durable it is
(append-only file, snapshots only, or nothing - see
[features/recovery.md](features/recovery.md#redis-durability)), and creates the
API token on first start. It refuses to start a second time on the same
machine (use `--restart`). Worker logs go to `./logs/` when
`logging.file_logging_enabled` is set.

### stop

Stops all Gleitzeit services running natively on **this** machine (other
machines sharing the Redis are not touched) and removes them from the worker
registry.

```bash
gleitzeit stop
```

| Option | |
|---|---|
| `--timeout N` | seconds to wait for a clean shutdown before killing (default 10) |
| `--force` | kill at once (SIGKILL) |
| `--validate / --no-validate` | check that everything stopped |
| `--redis-url URL` | Redis for the registry clean-up (also `REDIS_URL`) |

### token

Prints the API token: `$GLEITZEIT_API_TOKEN`, else `auth.token` in
gleitzeit.yaml, else the token file `~/.gleitzeit/api_token` (created by
`serve`). Where it came from is printed on stderr.

```bash
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/workflows/list
```

| Option | |
|---|---|
| `--create` | create the token file if no token is configured yet |

### docker init

Writes a self-contained Docker setup into a directory (default
`./gleitzeit-docker`): Gleitzeit of this version from PyPI, Redis and RustFS as
the archive. See [deployment.md](deployment.md#docker).

```bash
gleitzeit docker init --up
```

| Option | |
|---|---|
| `--up` | then build and start it (`docker compose up -d --build`) |
| `--force` | replace `Dockerfile`, `docker-compose.yml` and `README.md` (`.env` and `gleitzeit.yaml` are always kept) |

## Workflows

### submit

Submits workflow files (YAML or JSON) to a running Gleitzeit and prints each
run id.

```bash
gleitzeit submit examples/yaml/http.yaml
gleitzeit submit --show-result examples/yaml/claude_text.yaml
```

| Option | |
|---|---|
| `--format [yaml\|json]` | file format (default: from the file extension) |
| `--wait` | wait for each run to finish and print its status, its error if it has one (e.g. an invalid definition) and its task statuses |
| `--timeout N` | seconds to wait with `--wait` (default 300) |
| `--show-result` | print the results of the final tasks (implies `--wait`) |
| `--api-url URL` | the API (also `GLEITZEIT_API_URL`) |

### workflow list

Recent runs, newest first, live and archived: submit time, status, completed /
total tasks, name, run id.

```bash
gleitzeit workflow list --status failed --limit 20
```

| Option | |
|---|---|
| `--limit N` | how many (default 10) |
| `--status S` | only runs with this status |
| `--api-url URL` | the API |

### workflow status

One run: status, the run's own error (for example why its definition was
invalid - such a run fails with no tasks), submit and finish time, task
counts, and every task with its status and error. Works for archived runs too.

```bash
gleitzeit workflow status workflow-6f0c...
```

Option: `--api-url URL`.

### workflow cancel

Cancels running runs: their open tasks are cancelled and running tasks
stopped; each ends `cancelled`. A finished run stays as it ended (the command
reports it and exits 1). Several ids at once.

```bash
gleitzeit workflow cancel workflow-6f0c... workflow-81aa...
```

Option: `--api-url URL`.

### workflow pause / resume

`pause` stops a run from starting new tasks; `resume` lets it go on. Tasks
running at the pause finish; timers keep running and signals are received - a
pause stops starts, not time. A run can be paused once it has started (status
`running`, `waiting` or `scheduled`); while paused its status is `paused`.
Who paused and resumed it, when and why are recorded (run state and the
`workflow:paused` / `workflow:resumed` events). A paused run can be
cancelled. See [features/pause.md](features/pause.md).

```bash
gleitzeit workflow pause workflow-6f0c... --reason "check the first results"
gleitzeit workflow resume workflow-6f0c...
```

| Option | |
|---|---|
| `--reason TEXT` | why (pause only; recorded) |
| `--by NAME` | who (recorded; default `$USER`) |
| `--api-url URL` | the API |

### workflow replay

`gleitzeit workflow replay <id>` replays a finished run as a new run linked to
it - only what receives a different input runs again. Prints the version it
starts from, what is scheduled to run, what may run (decided by its recorded
input) and what is reused. See [features/replay.md](features/replay.md).

| Option | |
|---|---|
| `--from-task NAME` | run this task and everything after it again |
| `--version N\|head` | start from this version of the run's history |
| `--workflow FILE` | a corrected definition |
| `--reuse-items` | map / loop items of forced tasks are reused when their input is the same (default: they run) |
| `--wait` | wait for the replay; exit 1 unless it completes |
| `--api-url URL` | the API |

### workflow archive

`gleitzeit workflow archive [<id> ...]` archives finished runs now instead of
after `archive.keep_in_redis_days`: each is written to the archive, read back,
then removed from Redis - it stays readable (API, UI, replay). Running runs
are never archived; a run is archived only sealed and verified
([evidence](features/evidence.md)). See [features/archive.md](features/archive.md).

| Option | |
|---|---|
| `--finished-after TIME` / `--finished-before TIME` | runs finished in this window (local time, e.g. `2026-12-09T01:55`) |
| `--older-than 90m\|12h\|7d` | runs finished at least this long ago |
| `--status STATUS` | only runs with this final status (repeatable; `failed` includes cancelled) |
| `--all` | every finished run |
| `--dry-run` | only show which runs would be archived |
| `--api-url URL` | the API |

### workflow submit

Submits one file - the same as `gleitzeit submit`, with `--format`, `--wait`
and `--api-url`.

```bash
gleitzeit workflow submit my_workflow.yaml --wait
```

## Signals

### signal send

Sends signal NAME to a running workflow; a `signal/wait` task waiting for it
receives the payload. If no task waits for it yet, it is kept until one does.
See [features/signals.md](features/signals.md).

```bash
gleitzeit signal send workflow-6f0c... approve-post --payload '{"approved": true}'
```

| Option | |
|---|---|
| `--payload JSON` | a JSON object the waiting task receives (default `{}`) |
| `--sender NAME` | who sends it, recorded with the signal (default: `$USER`) |
| `--api-url URL` | the API |

## Workers

### worker list

The registered (live) workers: id, type, host, PID, shards, start time.

```bash
gleitzeit worker list
```

### worker stop

Stops one worker. It shuts down cleanly within one heartbeat, wherever it runs,
and `serve` does not start it again.

```bash
gleitzeit worker stop timer-0
gleitzeit worker stop task_execution-1@node-b --restart
```

Worker ids are `<type>-<index>@<node>`; `timer-0` is enough while only one
machine has a `timer-0`, otherwise give the full id. The API and UI are stopped
with `gleitzeit stop`, not here.

| Option | |
|---|---|
| `--restart` | restart it instead (`serve` starts it again, e.g. to reset its in-memory state) |

### ps

The running processes of every machine sharing the Redis - each worker, the
Redis monitor and the Loki exporter keep an entry in the worker registry by
heartbeat (60 s). A worker of this machine stopped by a signal shows as
`frozen` (also after its entry expired), one whose task process is stopped as
`task frozen` ([frozen processes](features/recovery.md#frozen-processes)).

```bash
gleitzeit ps --format json
```

| Option | |
|---|---|
| `-a, --all` | also stale registrations |
| `--format [table\|json\|simple]` | output format |
| `--services` | group by service type |
| `--redis-url URL` | Redis (default: from gleitzeit.yaml) |

### logs

Shows the logs of this machine's services. Natively (`gleitzeit serve`) these
are the files in `./logs/` (the directory `serve` was started in; only written
with `logging.file_logging_enabled`); SERVICE is a process name such as `api`,
`worker_task_execution` or `worker_timer-0`. It reads the files only while the
services run; otherwise look into `./logs/` directly.

When the Docker setup runs (the compose project `gleitzeit`, see
[deployment.md](deployment.md)), it shows `docker compose logs` instead; SERVICE
is then `gleitzeit` (API, UI and all workers), `redis` or `archive`. Without
SERVICE, all logs.

```bash
gleitzeit logs worker_task_execution -n 50
gleitzeit logs -f
```

| Option | |
|---|---|
| `-f, --follow` | follow the output |
| `-n, --tail N` | the last N lines |
| `-t, --timestamps` | show timestamps |
| `--since TIME` | Docker only: logs since a time (`10m`, `1h`, `2026-01-01`) |

To change how many workers run, set `count` in gleitzeit.yaml and restart -
see [deployment.md](deployment.md#scaling-workers). (There is no `scale`
command: one `serve` - or one container running it - starts all workers.)

## Other

### check-ids

```bash
gleitzeit check-ids                 # live and archived runs against 0.5.9's identifier rules
gleitzeit check-ids --format json
```

Reports run ids and stored definitions that the stricter rules of 0.5.9 refuse:
a run id with a final newline or a control character (accepted before), a
signal task whose signal name the API would refuse. **Read only** - nothing
is renamed or rewritten (sealed evidence names runs as they are). A live run
listed as "refused by the archive" cannot be archived and stays in Redis until
an administrator decides. Exit code 1 when something is listed.

### doctor

```bash
gleitzeit doctor                    # the archive: retention, storage, size, held-back runs
gleitzeit doctor --format json
```

What an operator should know about the archive. **Read only** - nothing in
Redis or the archive is changed. It reports:

- retention: with `archive.keep_in_archive_days` set, runs are *retired*
  (hidden and refused) - their content stays; **this is not erasure**
- the storage's state: filesystem and RustFS 1.0.6 verified; AWS S3 and MinIO
  unverified; a storage that overwrites on a create-only write (Garage v1.1.0,
  v2.1.0) unsupported - archiving is refused there and finished runs stay in
  Redis (with guidance on Redis memory). The result is that of the last
  check by `serve` or the archive worker.
- the archive's size by kind (manifests, blobs, objects, files, pointers,
  retired markers) - it only grows in 0.5.9
- runs kept in Redis because their archive was found incomplete before
  purging, with the reason
- the last garbage-collection report (unreferenced content, not deleted) and
  Redis memory

`gleitzeit serve` prints the retention and storage warnings at startup too.
Exit code 1 when a problem is found.

### retired show / remove / rotate-key

```bash
gleitzeit retired show patient-4711-ct          # inspect a retired run (local archive access)
gleitzeit retired show patient-4711-ct --manifest
gleitzeit retired remove patient-4711-ct --reason "test data, never published"
gleitzeit retired rotate-key
```

A run id is never used twice (live, archived, or retired when archive
retention or `DELETE /workflows/{id}` removed the run - see
docs/features/archive.md). `retired remove` makes a retired id usable again -
an administrator's decision, recorded in the archive (`audit/retired-removed/`);
an old export naming the id can then be confused with a new run.
`retired rotate-key` starts a new key for the markers (keyed digests of the
ids); earlier keys are kept and still checked. `retired show` is the
administrative way to inspect a retired run: its content stays in the archive
(0.5.9 deletes none), the API, lists and replay refuse it.

### report

`gleitzeit report <run id>` - the run's report as Markdown (result, outcome,
errors, tasks, history, the definition); `--json` the report object. Live or
archived runs. [features/reports.md](features/reports.md)

### export

`gleitzeit export <run>` writes the run as W3C PROV or a Workflow Run
RO-Crate - reconstructed from its records, live or archived. See
[features/export.md](features/export.md).

| Option | |
|---|---|
| `--format prov-json\|prov-n\|prov-jsonld\|prov-o\|ro-crate` | the format (default `prov-json`); `ro-crate` writes a zip |
| `--license URL\|TEXT` | `ro-crate`: its license (default: not specified - your decision) |
| `--profile metadata\|full\|redacted` | what leaves: `metadata` (default) the structure with pseudonyms and keyed digests; `full` everything; `redacted` everything under `--redaction` rules |
| `--redaction FILE` | the `redacted` profile's rules (YAML or JSON) |
| `--key-file FILE` | a key of your own - exports under it are comparable |
| `--validate` | also check it formally (PROV-CONSTRAINTS) with the local validator container; exit 1 invalid, 2 not checked |
| `-o, --out FILE` | write to a file (default: stdout; an `ro-crate` goes to `<run>.<profile>.crate.zip`) |
| `--api-url URL` | the API |

### prov validate

`gleitzeit prov validate <file>` checks a PROV document (PROV-JSON or
`.provn`) formally - PROV-CONSTRAINTS, with ProvToolbox's validator in a local
container (`docker build -t gleitzeit-prov-validator tools/prov-validator`
once). Exit code 0 valid, 1 invalid, 2 not checked (no validator, or it
failed). See [features/export.md](features/export.md#formal-validation-prov-constraints).

### diff

`gleitzeit diff <a> <b>` compares two runs task by task (live or archived);
`gleitzeit diff <replay>` compares a replay with its original. Root
divergences first, then the other differences with their reason. Exit code 0
same, 1 different, 2 inconclusive or an error. See
[features/diff.md](features/diff.md).

| Option | |
|---|---|
| `--scope result\|checks\|outputs\|all` | what counts (default `outputs`) |
| `--ignore PATTERN` | leave tasks out by name (repeatable; brackets literal: `fetch[*]`) |
| `--all` | list every task, not only those that differ |
| `--task NAME` | the values of one task in both runs |
| `--json` | the comparison as JSON |
| `--api-url URL` | the API |

### clean

Removes local files in the current directory: `--logs` (everything in
`./logs/`), `--cache` (Python caches such as `__pycache__`, `.pytest_cache`);
`--all` for both. Refuses while services run and asks before removing, unless
`--force`. The Docker setup is cleaned with `docker compose down -v` (that
removes its Redis and archive data too).

```bash
gleitzeit clean --logs
```

`--old-redis-logs` removes the log keys of Gleitzeit 0.5.2 and before from
Redis (`{shard:N}:log:...`). They expire within 48 hours by themselves; this
frees the memory at once. It is safe while services run, and takes
`--redis-url` (or `REDIS_URL`).
