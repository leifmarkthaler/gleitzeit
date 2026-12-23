# Configuration

Gleitzeit reads one YAML file, `gleitzeit.yaml`, and a few environment
variables. This page lists the settings that take effect; everything else in
the shipped file is listed under [Not read](#not-read) at the end.

```yaml
# gleitzeit.yaml (excerpt)
handlers:
  ollama:
    config:
      base_url: http://localhost:11434
      timeout: 300
workers:
  - worker_type: task_execution
    worker_class: gleitzeit.workers.task_execution_worker.TaskExecutionWorker
    count: 4
    max_concurrent: 5
archive:
  backend: filesystem
  path: ~/.gleitzeit/archive
```

## Where it is read

- `gleitzeit serve` reads `-c FILE` (default `./gleitzeit.yaml` in the
  directory it is started in). If that file does not exist, it uses the
  packaged default (`src/gleitzeit/config/gleitzeit.yaml.default`).
- `serve` passes the path of the file it loaded to every worker as
  `GLEITZEIT_CONFIG`, so `serve -c other.yaml` reaches all of them. Other
  commands (`gleitzeit token`, ...) read `$GLEITZEIT_CONFIG`, else
  `./gleitzeit.yaml`, else the packaged default.
- `serve --config-url URL` downloads the file first.

A file you provide **replaces** the default - nothing is merged. In
particular, a file without a `workers:` list starts no workers. Start from a
copy of the default:

```bash
python -c "import importlib.resources as r; print(r.files('gleitzeit.config').joinpath('gleitzeit.yaml.default').read_text())" > gleitzeit.yaml
```

(`gleitzeit docker init` writes the same copy next to its compose file.)
Changes take effect when the services are restarted (`gleitzeit serve
--restart`, or `docker compose restart gleitzeit`).

## handlers

Settings for the task handlers, by task type. The keys under `config:` are
what the handler reads.

```yaml
handlers:
  python:
    execution:
      mode: subprocess          # or: container
      container:                # used with mode: container
        # image: gleitzeit:<version>  # default: the image of this Gleitzeit version
        network: none
        memory: 512m
        cpus: 1.0
        pids_limit: 128
    config:
      default_timeout: 300
  shell:
    config:
      default_timeout: 300
      allowed_commands: []      # empty: any program; else e.g. [claude, git, jq]
  ollama:
    config:
      base_url: http://localhost:11434
      timeout: 300
      circuit_breaker:
        failure_threshold: 3
        success_threshold: 2
        reset_timeout: 60
  signal:
    config:
      signal_registry_ttl: 3600
```

| Key | Default | |
|---|---|---|
| `python.execution.mode` | `subprocess` | `subprocess`: a fresh process per task with the worker's user rights; `container`: a fresh Docker container per task - see [handlers/python.md](handlers/python.md) |
| `python.execution.container.*` | as above | image, network, memory, cpus, pids_limit of that container |
| `python.config.default_timeout` | 300 | timeout of a Python task without `timeout:` (seconds) |
| `shell.config.default_timeout` | 300 | the same for shell tasks |
| `shell.config.allowed_commands` | `[]` | programs shell tasks may run; empty = any - see [handlers/shell.md](handlers/shell.md) |
| `ollama.config.base_url`, `default_options` | | where Ollama runs, options for every request (a task always names its `model`) - see [handlers/ollama.md](handlers/ollama.md) |
| `ollama.config.timeout` | 300 | timeout of an Ollama task without `timeout:` |
| `ollama.config.circuit_breaker.*` | 5 / 2 / 60 / 3 (the shipped file: `failure_threshold: 3`) | `failure_threshold`, `success_threshold`, `reset_timeout`, `half_open_max_calls` - see [features/circuit_breaker.md](features/circuit_breaker.md) |
| `openai.config.endpoints`, `default`, `timeout` | | OpenAI-compatible services by name: `base_url`, `api_key_env` / `api_key_file` / `api_key` - see [handlers/openai.md](handlers/openai.md) |
| `vllm.config.*` | | `base_url`, `timeout`, `default_max_tokens`, `default_temperature`, `api_key`, `circuit_breaker` - see [handlers/vllm.md](handlers/vllm.md) |
| `timer.config.max_duration` | 86400 | longest `timer/sleep` in seconds |
| `signal.config.signal_registry_ttl` | 3600 | how long a signal sent by a `signal/send` task waits for a task to wait for it (seconds) |
| `kev.config.*` | | `base_url` (http://127.0.0.1:8009), `timeout` (600, per request), `max_concurrent`, `api_key_file` / `api_key` (or `KEV_API_KEY`) - see [handlers/kev.md](handlers/kev.md) |
| `http.config.user_agent` | `gleitzeit/<version> (+project URL)` | the User-Agent HTTP tasks send unless their `headers` set one; PubMed and the scholarly sources send the default |
| `http.config.max_response_mb` | `100` | the largest response body an HTTP task reads; a larger one fails the task |
| `http.config.allow_hosts` | `[]` | hosts HTTP tasks may call (globs, `*.example.org`); empty = any - checked at every redirect too |
| `http.config.deny_hosts` | `[]` | hosts HTTP tasks may never call (globs) |
| `http.config.deny_private` | `false` | refuse loopback, private, link-local and cloud-metadata addresses - also when a name resolves to one (a local Ollama or service is then out of reach for HTTP tasks) |
| `pubmed.config.*` | | `email`, `tool`, `timeout` (60, per request), `api_key_file` / `api_key` (or `NCBI_API_KEY`) - see [handlers/pubmed.md](handlers/pubmed.md) |
| `openalex.config.*`, `arxiv.config.*`, `crossref.config.*` | | `timeout` (60, per request), `rate_limit` (requests per second, across all workers), `email` (OpenAlex, Crossref) - see [handlers/academic.md](handlers/academic.md) |
| `academic.config.*` | | the same keys for all its sources, or per source (`openalex:`, ...); `pubmed:` for PubMed - see [handlers/academic.md](handlers/academic.md) |

A task's own `timeout:` always wins; without it the handler's default above
applies, else 300 s. Timeouts are 1-3600 s; longer waits are signal or timer
tasks.

## workers

The list of worker processes `serve` starts on this machine. Each entry:

| Key | |
|---|---|
| `worker_type` | `api`, `ui`, `task_execution`, `dependency`, `workflow_loader`, `retry`, `timer`, `signal`, `reconciliation`, `archive` |
| `worker_class` | the Python class (keep the value from the default file) |
| `count` | how many processes of this type (default 1; `api` and `ui` always 1) |
| `max_concurrent` | messages a process works on at once (default 10) |
| `batch_size` | at most this many new messages per read (default 10) |
| `block_timeout` | how long a read waits for new messages, in ms (default 5000) |
| `handler_configs` | per-worker handler settings, by protocol (`"ollama/v1": {base_url: ...}`), merged over `handlers:` for this worker type only - not timeouts, see below |
| `extra` | type-specific settings (the reconciliation worker reads `scan_interval`, `batch_size`, `lock_ttl`, `zombie_threshold`) |

Keep the reconciliation's `zombie_threshold` (default 600 s) well above
60 s. A dependency worker that dies while it starts a run leaves the run
`running` with nothing in flight until another worker takes the submission
over, which happens once the message has been idle for 60 s; a threshold
near a minute can fail such a run as stalled before it is recovered.

The worker that runs tasks is `task_execution`: its `count` times
`max_concurrent` is how many tasks run at once on this machine (default
2 x 5). Every process gets a worker id `<type>-<index>@<node>` (see
`GLEITZEIT_NODE_ID` below). Leave out a type to not run it on this machine -
see [deployment.md](deployment.md#several-machines).

The `host` / `port` under `extra` of `api` and `ui` are where they listen
(without them 0.0.0.0, 8000, 8004). `serve`'s `--api-host`, `--api-port`,
`--ui-host`, `--ui-port` override them, and `--port-offset N` adds N to both
ports.

Timeouts are not per worker: the timeout of a task that sets none is decided
when its workflow loads, from `handlers:` (the handler and lost-task
detection then use the same value). Set `default_timeout` / `timeout` there.

## archive

Where finished runs go and when. See [features/archive.md](features/archive.md).

| Key | Default | |
|---|---|---|
| `enabled` | `true` | `false`: finished runs stay in Redis |
| `backend` | `filesystem` | or `s3` |
| `path` | `~/.gleitzeit/archive` | the filesystem backend's directory |
| `s3.endpoint`, `s3.bucket`, `s3.region`, `s3.access_key`, `s3.secret_key` | | the s3 backend (credentials better as environment variables) |
| `keep_in_redis_days.completed` | 7 | completed runs (also with skips or failures) stay in Redis this long |
| `keep_in_redis_days.failed` | 30 | failed and cancelled runs |
| `keep_in_archive_days` | 0 | 0 = keep forever |
| `keep_stream_entries_days` | 1 | processed work-stream entries |
| `interval_seconds` | 60 | how often the archive worker runs |

## storage

| Key | Default | |
|---|---|---|
| `blob_threshold_kb` | 64 | a larger result is stored once as a blob and passed as a reference |
| `max_value_mb` | 50 | a larger single value fails the task |

## auth

`auth.token`: the API token, if you want to set it here rather than use the
generated token file. See [authentication.md](authentication.md).

## logging

| Key | Default | |
|---|---|---|
| `file_logging_enabled` | `true` in the default file | write each process's output to `./logs/<process>_<time>.log` |
| `file_max_bytes`, `file_backups` | 10485760, 3 | rotate a process's log file at this size into this many parts (`.log.1`, ...) |
| `file_keep` | 5 | keep the files of a process's last this many starts |
| `ttl.debug`, `ttl.info`, `ttl.warning`, `ttl.error` | 21600, 172800, 604800, 2592000 | how long log lines stay in Redis (seconds: 6 h, 48 h, 7 days, 30 days; critical lines go with errors) |
| `max_entries.debug`, `.info`, `.warning`, `.error`, `.run` | 50000, 200000, 50000, 50000, 2000 | at most this many lines in Redis (all shards together; `run`: one run's own lines) |
| `loki.enabled`, `loki.url`, `loki.batch_size`, `loki.poll_interval` | off | also ship logs to a Loki server |

How logs are stored: [features/logs.md](features/logs.md).

## redis

| Key | Default | |
|---|---|---|
| `monitoring.enabled` | `true` | run the Redis monitor ([features/monitoring.md](features/monitoring.md)) |
| `monitoring.interval_seconds` | 30 | how often it looks |
| `monitoring.keep_hours` | 48 | how long its samples are kept |
| `monitoring.limits.*` | see the file | when a condition starts: `memory_warning` 0.80 / `memory_error` 0.95 of `maxmemory`, `unbounded_memory_bytes` (no limit and more used), `latency_ms` 100, `lag` 1000, `pending_age_s` 1800 |

`serve` and its workers connect to the Redis given by `--redis-url` or
`REDIS_URL` (default `redis://localhost:6379`), with all of that URL: user and
password (`redis://user:password@host:6379`), database (`.../2`) and TLS
(`rediss://`). `gleitzeit ps` reads `REDIS_URL`, else `redis.url`, else the
`redis.single_node` section (`host`, `port`, `db`) of this file; keep them
consistent with the URL `serve` uses.

## Environment variables

A variable that is set (and not empty) wins over the configuration file.

| Variable | |
|---|---|
| `REDIS_URL` | the Redis for `serve`, `stop`, `ps`, `process`, `worker` (same as `--redis-url`) |
| `GLEITZEIT_CONFIG` | the configuration file; `serve` sets it for its workers |
| `CONFIG_URL` | same as `serve --config-url` |
| `GLEITZEIT_NODE_ID` | this machine's name in worker ids (`task_execution-0@<node>`); default: the host name. Set it when host names are not unique, or to run two `serve` on one host |
| `GLEITZEIT_API_URL` | the API for `submit`, `workflow ...`, `signal send` and the Python client (`GleitzeitClient()`, `.run()`) when none is given (default `http://127.0.0.1:8000`) |
| `GLEITZEIT_API_TOKEN` | the API token (wins over `auth.token` and the token file) |
| `GLEITZEIT_TOKEN_FILE` | the token file (default `~/.gleitzeit/api_token`) |
| `GLEITZEIT_LABELS` | labels the client adds to every run it submits (comma-separated, e.g. `test`) |
| `KEV_API_KEY` | the bearer key for a Kev server started with one (else `handlers.kev.config.api_key_file`) |
| `NCBI_API_KEY` | the NCBI API key for PubMed (else `handlers.pubmed.config.api_key_file`) |
| `GLEITZEIT_ARCHIVE_BACKEND` | overrides `archive.backend` |
| `GLEITZEIT_ARCHIVE_PATH` | overrides `archive.path` (the filesystem archive's directory) |
| `GLEITZEIT_S3_ENDPOINT`, `GLEITZEIT_S3_BUCKET` | override `archive.s3.endpoint` / `bucket` |
| `GLEITZEIT_S3_ACCESS_KEY`, `GLEITZEIT_S3_SECRET_KEY` | archive credentials (override `archive.s3.*`) |
| `GLEITZEIT_MAX_TASKS_PER_WORKFLOW` | most tasks a run may have, including map and loop instances (default 10000) |
| `GLEITZEIT_MAX_LOOP_ITERATIONS` | the highest `max_iterations` a loop may ask for (default 100) - a guard against runaway loops; set it where the server runs |
| `GLEITZEIT_MAX_COMMITS_PER_RUN` | most graph versions a run may have - each loop iteration, map expansion and set of added tasks is one (default 200); an agent loop with a map per round uses two per round |
| `GLEITZEIT_ALLOWED_PATHS`, `GLEITZEIT_MAX_FILE_SIZE_MB`, `GLEITZEIT_MAX_WORKFLOW_SIZE_MB`, `GLEITZEIT_BLOCKED_EXTENSIONS` | limits for file access by `file` tasks (`type: file`: reads files on the worker - an older task type; for files of a run see [features/files.md](features/files.md)) and the workflow loader (comma-separated paths / extensions; sizes in MB) |

### Run limits as a fixed profile: `gleitzeit.limits`

The three run-limit variables above are read by each process from its own
environment when it starts - the server when a definition is submitted, each
worker when it adds a map's items or a loop's iteration - and no process
reports its limits to another. So no single query states what every process of
a deployment applies. `gleitzeit.limits` states what can be checked:

```python
from gleitzeit import limits

limits.DEFAULTS     # {"graph_versions": 200, "loop_iterations": 100, "map_items": 1000,
                    #  "map_items_default": 100, "run_tasks": 10000, "nesting_depth": 3}
limits.OVERRIDES    # the variable that changes each limit, where there is one
limits.effective()  # this process's limits, from the code that enforces them
limits.fixed_profile_problems()   # [] exactly when none of the variables is set here
```

A server and workers started from an environment where
`fixed_profile_problems()` is empty apply `DEFAULTS`; `gleitzeit serve` starts
its workers with its own environment. Workers started elsewhere (`serve
--workers-only` on another host) are outside what this can establish.

`serve` itself sets `LOG_LEVEL` for its workers; you do not set it. There is no
`GLEITZEIT_LOG_LEVEL`; use `gleitzeit serve --log-level debug`.

Tasks do not see the worker's environment: Python and shell tasks get a
minimal one (PATH, HOME, USER, ...) plus what the task passes in `env`.

## Not read

Keys that had no effect were removed from the shipped file in 0.3.2
(`redis.health` / `shutdown`, `sharding`, `monitoring`, `security.cors`, the
unread `logging` keys, `handlers.file.config`, the unread
`handlers.signal.config` keys). A file of your own may still have them -
they are ignored. Two things to know:

- `handlers.*.execution.mode` is read for `python` only (`subprocess` or
  `container`); the other handlers run in the worker.
- **`workers[].enabled_task_types` - do not use it.** It limits which handlers
  a task execution worker loads, but tasks are not routed by type: every task
  execution worker reads the same queue, so a limited worker takes tasks of
  other types too - and fails them ("No handler available"). The worker warns
  at start when it is set.

Read, although it may look otherwise: `redis.mode` (must be `single`), and
`serve.api` / `serve.ui` (host and port - the UI finds the API through them).
