# Deployment

How to run Gleitzeit beyond `gleitzeit serve` on a laptop: in Docker, on
several machines that share one Redis, and with more or fewer workers. For the
settings themselves see [configuration.md](configuration.md).

## Docker

```bash
pip install gleitzeit
gleitzeit docker init --up                 # writes ./gleitzeit-docker and starts it
cd gleitzeit-docker
docker compose exec gleitzeit gleitzeit token   # the API token (UI login)
```

Without Python on the machine, `scripts/install-docker.sh` does the same: it
runs `gleitzeit docker init` in a throwaway container, starts the setup, waits
until it is healthy and prints the URLs and the token.

```bash
sh scripts/install-docker.sh [DIRECTORY]        # default ./gleitzeit
# GLEITZEIT_VERSION=0.6.0 pins a version, GLEITZEIT_WHEEL=path installs a local wheel
```

The setup is three containers:

| Service | |
|---|---|
| `gleitzeit` | one container running `gleitzeit serve` (API, UI, all workers), built from PyPI (or a wheel in `wheels/`) |
| `redis` | Redis 7 with `appendonly yes`, data in a volume; not published on the host |
| `archive` | RustFS, an S3-compatible store for the [archive](features/archive.md) of finished runs |

| File | |
|---|---|
| `docker-compose.yml` | the services; API and UI are published on `127.0.0.1:8000` and `127.0.0.1:8004` only |
| `Dockerfile` | installs Gleitzeit, runs as an unprivileged user |
| `gleitzeit.yaml` | the configuration, mounted into the container - edit it, then `docker compose restart gleitzeit` |
| `.env` | random archive credentials, generated once - keep it private |

```bash
docker compose logs -f gleitzeit     # logs
docker compose down                  # stop; Redis data, archive and token are kept
docker compose down -v               # stop and delete all data
```

- Tasks run inside the `gleitzeit` container: shell tasks can use only the
  programs installed there, and files they read must be mounted (add a volume).
- Ollama on the host: in `gleitzeit.yaml`, set `base_url` of the task execution
  worker's `handler_configs` entry `"ollama/v1"` to
  `http://host.docker.internal:11434`. That entry overrides
  `handlers.ollama.config.base_url`, so changing only the global key has no
  effect while it is there.
- Upgrade: `pip install -U gleitzeit`, then `gleitzeit docker init --force` in
  the directory (keeps `.env` and `gleitzeit.yaml`) and
  `docker compose up -d --build`.
- Put a TLS proxy in front before publishing the ports beyond 127.0.0.1.

The repository has the same setup for development in `docker/`
(`docker compose -f docker/docker-compose.yml up -d --build`, or `make up`,
which also creates `docker/.env`).

## Several machines

All coordination goes through one shared Redis; the machines never talk to
each other directly. One machine runs the API and UI (and usually workers),
the others run workers only.

What every setup needs:

1. **One Redis** reachable from all machines. Workers use the whole Redis URL
   - user, password, database, `rediss://` for TLS; still, keep Redis on a
   private network. Run it with `appendonly yes` so a Redis restart loses
   nothing (`serve` reports the persistence it finds). Gleitzeit runs on one
   Redis node; Redis Cluster is not supported (the keys of a run are laid out
   for it already).
2. **One shared archive.** Every machine's archive worker moves finished runs
   into the archive, and every machine must reach the same one - use the `s3`
   backend (RustFS, MinIO, AWS S3, ...) or a directory all machines share. See
   [features/archive.md](features/archive.md).
3. **The API token** for clients on other machines. Workers don't need it (they
   talk to Redis, not the API). See [authentication.md](authentication.md).
   The API and UI speak plain HTTP and listen on all network interfaces
   (`0.0.0.0`) by default: before other machines reach them, put a
   TLS-terminating proxy in front, or bind them to a private address
   (`--api-host`, `--ui-host`).
4. **The same handlers everywhere.** A task runs on whichever machine takes it:
   programs for shell tasks, Python packages, files and the Ollama URL must
   work on every worker machine.

```yaml
# gleitzeit.yaml on every machine
archive:
  backend: s3
  s3:
    endpoint: http://archive-host:9000
    bucket: gleitzeit
# credentials: GLEITZEIT_S3_ACCESS_KEY / GLEITZEIT_S3_SECRET_KEY
```

```bash
# Main machine: API, UI and workers
gleitzeit serve --redis-url redis://redis-host:6379
gleitzeit token                     # the token for clients elsewhere

# Further machines: workers only
gleitzeit serve --workers-only --redis-url redis://redis-host:6379
```

```python
# A client on another machine
async with GleitzeitClient("http://192.0.2.10:8000", api_key=token) as client:
    ...
```

### Worker ids

Every worker has the id `<type>-<index>@<node>`, e.g. `task_execution-0@node-b`.
The node is `GLEITZEIT_NODE_ID`, or the host name (up to the first dot). The
ids are the Redis consumer names, and they must differ between machines: a
worker re-reads its own pending messages, and with the same name it would also
re-run messages another machine's worker is still processing. So:

- Give each machine a unique host name, or set `GLEITZEIT_NODE_ID`
  (`GLEITZEIT_NODE_ID=node-b gleitzeit serve --workers-only ...`).
- Keep the node name stable across restarts - a restarted worker finds the
  messages it held before by its id.

`gleitzeit worker list` shows every machine's workers. `gleitzeit worker stop
timer-0` works while only one machine has a `timer-0`; otherwise give the full
id (`timer-0@node-b`). `gleitzeit stop` stops the services on the machine it
runs on, not the others.

### What runs where

Each `serve --workers-only` starts the full `workers:` list of its
configuration minus API and UI - also one archive, reconciliation, signal and
retry worker and two timer workers per machine. That is safe: the archive
worker archives each run under a lock, the signal worker elects a leader,
timers fire exactly once (atomic Lua), reconciliation locks per shard, and the
other workers share their stream through consumer groups. To keep a worker
machine lean, give it a configuration whose `workers:` list has only
`task_execution` (with a larger `count`), and run the rest on the main machine.

Running workers on several machines is not covered by the test suite yet; the
pieces above are tested on one machine.

### Upgrading

Run every worker at the same version. Stop the dependency workers - on every
machine - before upgrading them: a run that a dependency worker of one version
began to start and one of the other version took over can have its first
tasks miscounted. See the changelog's upgrade notes for each release.

## Scaling workers

How many tasks run at once on a machine is `count` x `max_concurrent` of the
`task_execution` entry in `workers:` (default 2 x 5):

```yaml
workers:
  - worker_type: task_execution
    worker_class: gleitzeit.workers.task_execution_worker.TaskExecutionWorker
    count: 4             # processes
    max_concurrent: 5    # tasks per process at once
```

Change it and restart (`gleitzeit serve --restart`, or `docker compose restart
gleitzeit`). More machines add capacity the same way. A single worker can be
stopped or restarted without touching the others: `gleitzeit worker stop ID
[--restart]`.

LLM tasks are usually limited by the model server, not by Gleitzeit: more
`task_execution` slots than Ollama can serve in parallel only make tasks wait
longer.

With the default of one dependency worker, a newly submitted run can start
with a short delay while a large finished run is being finalised. With more
than one (`count` of the `dependency` entry), the dependency workers read the
same streams in one consumer group, so another one can start the new run.
