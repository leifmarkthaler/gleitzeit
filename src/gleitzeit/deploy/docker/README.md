# Gleitzeit @GLEITZEIT_VERSION@ with Docker

Written by `gleitzeit docker init`. Three containers: Gleitzeit (API, UI and
all workers), Redis, and RustFS as the archive of finished runs.

```bash
docker compose up -d --build                    # start (first build: a minute)
docker compose exec gleitzeit gleitzeit token   # the API token
```

- UI: http://127.0.0.1:8004 (log in with the token)
- API: http://127.0.0.1:8000 (header `X-API-Key: <token>`), docs at /docs

Submit a workflow from your machine (with `pip install gleitzeit`):

```bash
export GLEITZEIT_API_TOKEN=$(docker compose exec -T gleitzeit gleitzeit token 2>/dev/null)
gleitzeit submit --show-result my_workflow.yaml
```

## Files

| File | |
|---|---|
| `docker-compose.yml` | the three services; ports on 127.0.0.1 only |
| `Dockerfile` | installs gleitzeit @GLEITZEIT_VERSION@ from PyPI (or a wheel from `wheels/`) |
| `gleitzeit.yaml` | the configuration, mounted into the container - edit, then `docker compose restart gleitzeit` |
| `.env` | archive credentials (random, generated) - keep private |

## Everyday commands

```bash
docker compose logs -f gleitzeit     # logs
docker compose restart gleitzeit     # after editing gleitzeit.yaml
docker compose down                  # stop; data (Redis, archive, token) is kept
docker compose down -v               # stop and delete all data
```

## Notes

- Tasks run inside the Gleitzeit container: `shell` tasks can only use
  programs installed there, and files they read must be mounted (add a volume
  in `docker-compose.yml`).
- Ollama on the host: in `gleitzeit.yaml`, set `base_url` of the task execution
  worker's `handler_configs` entry `"ollama/v1"` to
  `http://host.docker.internal:11434`. That entry overrides
  `handlers.ollama.config.base_url`, so changing only the global key has no
  effect while it is there.
- Upgrading: `pip install -U gleitzeit`, run `gleitzeit docker init --force`
  in this directory (keeps `.env` and `gleitzeit.yaml`), then
  `docker compose up -d --build`.
