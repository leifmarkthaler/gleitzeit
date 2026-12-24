# Running Gleitzeit with Docker

Three ways - the same three containers each time:

| | Needs | Installs Gleitzeit from |
|---|---|---|
| `scripts/install-docker.sh` (or `curl ... \| sh`, see the main README) | Docker | PyPI |
| `gleitzeit docker init [DIR] [--up]` | the package (`pip install gleitzeit`) | PyPI (this version) |
| `make up` / this directory | the repository | the source code |

The first two write a self-contained directory (`Dockerfile`,
`docker-compose.yml`, `gleitzeit.yaml`, `.env` with random archive
credentials, a README) that you run with `docker compose` there. The rest of
this page describes the setup in this directory (built from source); the
generated one works the same way.

One image runs `gleitzeit serve` - the same supervisor as a native install - with
the API, UI and all workers. Redis runs in a second container, and
[RustFS](https://github.com/rustfs/rustfs) (an S3-compatible object store) in a
third, as the **archive** of finished runs (see
[docs/features/archive.md](../docs/features/archive.md)).

```bash
# from the repository root
docker compose -f docker/docker-compose.yml up -d --build   # or: make up
docker compose -f docker/docker-compose.yml logs -f         # or: make logs
docker compose -f docker/docker-compose.yml down            # or: make down
```

- API: http://127.0.0.1:8000, UI: http://127.0.0.1:8004
- Both need the **API token** (the UI asks for it once). On first start `serve`
  generates one and keeps it in the `gleitzeit_token` volume:
  `docker compose -f docker/docker-compose.yml exec gleitzeit gleitzeit token`
  prints it. To use your own, set `GLEITZEIT_API_TOKEN` when running compose.
- Ports are published on **127.0.0.1 only**. Traffic is plain HTTP: before
  making the ports reachable from other machines, put a TLS proxy in front
  (otherwise the token travels unencrypted).
- Redis is internal to the compose network (it does not clash with a Redis on
  your host) and keeps its data in the `gleitzeit_redis-data` volume.
- The archive (RustFS 1.0.6, service `archive`) is internal too; its data is in
  the `gleitzeit_archive-data` volume. Its credentials are in `docker/.env`,
  which `make up` creates once with random keys (git-ignored, mode 600). Without
  `make`, create it yourself:
  `GLEITZEIT_S3_ACCESS_KEY=...` and `GLEITZEIT_S3_SECRET_KEY=...` (compose
  refuses to start without them - there are no default credentials). To open
  the RustFS web console, add `ports: ["127.0.0.1:9001:9001"]` to the service.
- `make clean` (`down -v`) deletes all volumes - including the archive.

## Configuration

`./gleitzeit.yaml` is mounted read-only into the container. Edit it and run
`make restart`. Things to know inside a container:

- **Ollama / services on your machine**: `localhost` is the container itself.
  Use `http://host.docker.internal:11434`: in `gleitzeit.yaml`, set `base_url`
  of the task execution worker's `handler_configs` entry `"ollama/v1"`. That
  entry overrides `handlers.ollama.config.base_url`, so changing only the global
  key has no effect while it is there.
- **Python tasks** run with `execution.mode: subprocess` (the default) inside the
  container. `mode: container` (one hardened container per task) needs a Docker
  CLI/daemon, which this image does not have - such tasks fail instead of
  silently running unisolated.

## How it behaves

- `serve` starts every worker from the config (honouring `count`) and restarts
  crashed workers: at once up to 3 times in 5 minutes, then after growing
  waits (up to 5 minutes) - it never gives up.
- `docker stop` / `docker compose down` send SIGTERM: `serve` gives the workers
  10 seconds to finish, then kills them. The compose file allows 30 seconds.
- `restart: unless-stopped` brings the stack back after a Docker or host restart.

## Files

- `Dockerfile` - installs Gleitzeit from `uv.lock` (exact pinned versions) as a
  regular package, runs as an unprivileged user, healthcheck on `/health`.
- `docker-compose.yml` - Redis, the `gleitzeit` service and the archive (RustFS).
- The build context is filtered by `/.dockerignore` (allow-list: only
  `pyproject.toml`, `uv.lock`, `README.md`, `MANIFEST.in` and `src/`).
