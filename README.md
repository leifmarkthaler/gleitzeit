# Gleitzeit

Distributed workflow orchestration system built on Redis Streams.

**Version:** 0.1.3
**Python:** 3.11+
**License:** MIT

---

## What It Does

Gleitzeit orchestrates multi-step workflows by breaking them into tasks and executing them as a directed acyclic graph (DAG).

**Key capabilities:**
- Execute tasks in parallel when dependencies allow
- Coordinate task execution across dependencies
- Loops with a limit: revise until approved, at most N times - [docs/patterns/loop.md](docs/patterns/loop.md)
- Map: one task - or a chain of tasks, or a loop - per item of a list (one agent per document), results collected in order - [docs/patterns/map.md](docs/patterns/map.md)
- Add tasks to a running workflow (an agent planning the next steps, a person fixing a run) - recorded in a verifiable, append-only history - [docs/features/run_history.md](docs/features/run_history.md)
- Join rules: quorums (`min_succeeded`), merges after a choice (`any_succeeded`), first answer wins (`first_succeeded` + `cancel_remaining`), tolerated failures (`all_done`, `optional`) - [docs/patterns/join_rules.md](docs/patterns/join_rules.md)
- Retry transient failures (connection errors, timeouts, HTTP 5xx) with exponential backoff - errors in task code (e.g. a Python exception) fail the task immediately
- Scale horizontally by adding more workers
- Monitor execution in real-time via API or web UI

**Use cases:**
- Data pipelines (ETL, data processing)
- Multi-step automation (API calls, file processing, validation)
- LLM workflows (chaining prompts, validation, post-processing)
- Integration workflows (coordinate multiple services)

Gleitzeit is built for reliability - workers are stateless, all state lives in Redis, and the system recovers gracefully from failures.

## Installation

**With pip** (Python 3.11+, a running Redis):
```bash
pip install gleitzeit
gleitzeit serve
```

**With Docker only** - no Python needed; Gleitzeit, Redis and RustFS (archive)
in containers, started and checked, prints the URLs and the API token:
```bash
curl -fsSL https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.1.3/scripts/install-docker.sh | sh
```
Or, with the package installed: `gleitzeit docker init --up` writes the same
setup into `./gleitzeit-docker` and starts it.

**From source** (development):
```bash
pip install -e .            # or: uv sync
```

## Quick Start

**1. Start Redis:**
```bash
redis-server
```

**2. Start Gleitzeit:**
```bash
gleitzeit serve
```

On first start `serve` creates the **API token** that every API request (and
the UI login) needs; `gleitzeit token` prints it. The client and CLI on the same
machine find it themselves.

**3. Submit a workflow:**
```python
from gleitzeit.client import GleitzeitClient

async with GleitzeitClient('http://localhost:8000') as client:   # api_key=... on other machines
    workflow = {
        'name': 'Hello World',
        'tasks': [{
            'id': 'greet',
            'type': 'python',
            'params': {
                'code': 'result = {"message": "Hello, World!"}'
            }
        }]
    }

    response = await client.submit_workflow(workflow)
    result = await client.wait_for_workflow(response.workflow_id)
    print(result)
```

## Task Types

Gleitzeit can execute:

- **Python code** (`type: 'python'`)
- **HTTP requests** (`type: 'http'`)
- **Timers/delays** (`type: 'timer'`)
- **Signals** (`type: 'signal'`)
- **Data validation** (`type: 'validation'`)
- **LLMs** (Ollama, vLLM)
- **File operations** (`type: 'file'`)
- **Command-line programs** (`type: 'shell'`, e.g. the Claude Code CLI) - [docs/handlers/SHELL_HANDLER.md](docs/handlers/SHELL_HANDLER.md)

## Agentic patterns

Runnable multi-agent workflows (fan-out, race, voting, reflection loop, router, human approval, planner) with the Claude Code CLI and Ollama: [examples/agentic/](examples/agentic/).

## Example Workflow

In Python ([docs/PYTHON_API.md](docs/PYTHON_API.md)):

```python
import gleitzeit
from gleitzeit import http

@gleitzeit.task
def count(data):
    return {"processed": len(data)}

@gleitzeit.workflow
def pipeline():
    data = http("https://jsonplaceholder.typicode.com/posts")
    result = count(data)                          # depends on the http task
    http("https://httpbin.org/post", "POST", json=result)

run = pipeline.run()
print(run["count"])                               # {'processed': 100}
```

The same as YAML (`gleitzeit submit --show-result pipeline.yaml`):

```yaml
name: pipeline
tasks:
  - name: fetch
    type: http
    params: {url: "https://jsonplaceholder.typicode.com/posts"}
  - name: count
    type: python
    depends_on: [fetch]
    params:
      code: |
        result = {"processed": len(inputs["fetch"])}
  - name: save
    type: http
    method: http/post
    depends_on: [count]
    params: {url: "https://httpbin.org/post", json: "${count}"}
```

## CLI Commands

```bash
# Start services
gleitzeit serve

# Check status
gleitzeit ps

# View logs
gleitzeit logs <service>

# Stop services
gleitzeit stop
```

## Architecture

```
Client → API (port 8000) → Redis Streams → Workers → Handlers
```

**Components:**
- **Workers:** Self-registering processes (task execution, dependency resolution, etc.)
- **Redis Streams:** Event bus for communication
- **Handlers:** Execute different task types
- **State:** Single source of truth in Redis

All workers are stateless and horizontally scalable.

## Configuration

Edit `gleitzeit.yaml` to configure:
- Worker counts and scaling
- Handler settings (timeouts, retries)
- Redis connection
- Logging and monitoring

## API

REST API on port 8000 (every endpoint except `/health` needs the token):

```bash
TOKEN=$(gleitzeit token)

# Submit workflow
curl -X POST http://localhost:8000/workflows/submit \
  -H "X-API-Key: $TOKEN" -H "Content-Type: application/json" \
  -d '{"workflow": {...}}'

# Check status
curl -H "X-API-Key: $TOKEN" http://localhost:8000/workflows/{workflow_id}

# Get results
curl -H "X-API-Key: $TOKEN" http://localhost:8000/tasks/{task_id}/result
```

Web UI: http://localhost:8004 (log in once with the token)

## Security

- One API token protects the API and the UI ([details](docs/api/API_AUTHENTICATION.md)):
  from `$GLEITZEIT_API_TOKEN`, `auth.token` in `gleitzeit.yaml`, or
  `~/.gleitzeit/api_token` (generated, mode 0600). There are no user accounts:
  whoever has the token has full access.
- The UI uses an HttpOnly, SameSite=Strict cookie and refuses cross-site requests.
- `serve` binds to the configured hosts; API and UI speak plain HTTP - put a TLS
  proxy in front before exposing them beyond localhost. Keep Redis private.
- Python tasks run as the Gleitzeit user (`handlers.python.execution.mode:
  subprocess`) - only run workflows you trust, or use `container` for isolation.
  The same goes for `shell` tasks; `handlers.shell.config.allowed_commands`
  limits which programs they may run.

## Documentation

- **Quick Start:** [docs/api/QUICK_START.md](docs/api/QUICK_START.md)
- **Python:** [docs/PYTHON_API.md](docs/PYTHON_API.md) (workflows as functions), [docs/CLIENT_GUIDE.md](docs/CLIENT_GUIDE.md) (the client)
- **Architecture:** [docs/ARCHITECTURE_OVERVIEW.md](docs/ARCHITECTURE_OVERVIEW.md)
- **All Documentation:** [docs/](docs/)

## Project Structure

```
gleitzeit/
├── src/gleitzeit/      # Source code
│   ├── api/            # REST API
│   ├── client/         # Python SDK
│   ├── workers/        # Worker implementations
│   ├── handlers/       # Task handlers
│   └── core/           # Core utilities
├── docs/               # Documentation
├── examples/           # Example workflows
├── tests/              # Tests
└── gleitzeit.yaml      # Configuration
```

## Development

```bash
# Install with test dependencies
pip install -e ".[test]"

# Run tests (unit tests always; tests needing Redis or a running
# `gleitzeit serve` are skipped with a reason when those aren't available)
pytest
pytest -m "not api and not redis"   # unit tests only
pytest --run-slow                    # also the stress tests

# Development mode with auto-reload
gleitzeit serve --dev-mode
```

## How It Works

1. Client submits workflow to API
2. Workflow Loader validates and creates tasks
3. Dependency Worker tracks task readiness
4. Task Execution Workers execute via handlers
5. Results stored in Redis
6. Client retrieves results

All communication happens through Redis Streams. Workers self-register with heartbeats. Transient failures are retried with exponential backoff (per-task `retry:`); code errors fail fast.

## Deployment

**Single Machine:**
```bash
gleitzeit serve                  # Ctrl+C stops everything
gleitzeit stop                   # or stop it from another terminal
```

**Docker** (Redis + one container running `gleitzeit serve`):
```bash
gleitzeit docker init --up                                   # from the installed package
docker compose -f docker/docker-compose.yml up -d --build    # from source: make up
```
See [docker/README.md](docker/README.md).

**Multi-Machine:**
```bash
# Coordinator (API + workers)
gleitzeit serve

# Workers only
gleitzeit serve --workers-only --redis-url redis://coordinator:6379
```

## Monitoring

- Service status: `gleitzeit ps`
- Redis streams: `redis-cli xlen "{shard:0}:task:ready"`
- Logs: `gleitzeit logs <service>`
- Web UI: http://localhost:8004

## Recovery

Gleitzeit handles failures at four levels:

1. **ACK Control:** Workers acknowledge messages
2. **Consumer Groups:** Redis manages delivery
3. **XCLAIM Recovery:** Reclaim stuck messages
4. **Retry Worker:** Exponential backoff

See [docs/RECOVERY_SYSTEM.md](docs/RECOVERY_SYSTEM.md)

## Performance

Typical throughput:
- 100-1000 tasks/second (depends on task complexity)
- Horizontally scalable
- Low overhead (<100ms per task)

## Contributing

Personal project. Feel free to fork and adapt.

## License

MIT - see LICENSE file

---

**Version 0.1.3**
