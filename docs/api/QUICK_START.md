# Gleitzeit API Quick Start

## Install and start

```bash
pip install -e .            # from the repository root
redis-server                # Redis must be running
gleitzeit serve             # API on :8000, UI on :8004, all workers
```

Options: `--api-host/--api-port`, `--ui-host/--ui-port`, `--no-ui`,
`--api-only`, `--workers-only`. With Docker: see [docker/README.md](../../docker/README.md).

## The API token

Every endpoint except the health probes needs the API token. `gleitzeit serve`
creates one on first start; print it with:

```bash
gleitzeit token
```

The Python client and the CLI find it themselves. Details:
[API_AUTHENTICATION.md](API_AUTHENTICATION.md).

## Submit a workflow

### CLI

```bash
gleitzeit submit --wait my_workflow.yaml          # wait, show task statuses
gleitzeit submit --show-result my_workflow.yaml   # ... and print the final result
```

### curl

```bash
TOKEN=$(gleitzeit token)

curl -X POST http://localhost:8000/workflows/submit \
  -H "X-API-Key: $TOKEN" -H "Content-Type: application/json" \
  -d '{"workflow": {"name": "hello", "tasks": [
        {"name": "greet", "type": "python", "params": {"code": "result = \"Hello, World!\""}}]}}'

curl -H "X-API-Key: $TOKEN" http://localhost:8000/workflows/<workflow_id>
```

### Python

Workflows as functions ([PYTHON_API.md](../PYTHON_API.md)):

```python
import gleitzeit

@gleitzeit.task
def numbers():
    return list(range(10))

@gleitzeit.task
def total(values):
    return sum(values)

@gleitzeit.workflow
def pipeline():
    total(numbers())              # numbers' result goes into total

run = pipeline.run()              # submit, wait
print(run["total"])               # 45
```

Or the client with a definition as a dict ([CLIENT_GUIDE.md](../CLIENT_GUIDE.md)):

```python
import asyncio
from gleitzeit.client import GleitzeitClient

async def main():
    async with GleitzeitClient() as client:          # api_key=... for another machine
        response = await client.submit_workflow({
            "name": "pipeline",
            "tasks": [
                {"name": "numbers", "type": "python", "params": {"code": "result = list(range(10))"}},
                {"name": "total", "type": "python", "depends_on": ["numbers"],
                 "params": {"code": "result = sum(inputs['numbers'])"}},
            ],
        })
        await client.wait_for_workflow(response.workflow_id)
        for task in await client.get_workflow_tasks(response.workflow_id):
            print(task["name"], task["status"],
                  await client.get_task_result(task["task_id"], response.workflow_id))

asyncio.run(main())
```

A task reads the results of the tasks it depends on as `inputs['<task id>']`,
or via `${<task id>.<field>}` references in its params. More: [examples/](../../examples/).

## Common patterns

```yaml
name: patterns
tasks:
  # parallel: no depends_on -> a and b run at the same time
  - name: a
    type: python
    params: {code: "result = 1"}
  - name: b
    type: python
    params: {code: "result = 2"}

  # fan-in: runs once, after both
  - name: combine
    type: python
    depends_on: [a, b]
    params: {code: "result = inputs['a'] + inputs['b']"}

  # transient failures (network, timeouts, HTTP 5xx) are retried; code errors fail at once
  - name: fetch
    type: http                 # GET; other methods on the task: method: http/post
    retry: {max_attempts: 4}
    params: {url: "https://example.com/data.json"}
```

## Monitoring

```bash
curl -H "X-API-Key: $TOKEN" http://localhost:8000/workflows/<id>/tasks
curl -H "X-API-Key: $TOKEN" http://localhost:8000/tasks/<task_id>/result
curl -H "X-API-Key: $TOKEN" http://localhost:8000/workers/
curl http://localhost:8000/health/           # public: liveness for load balancers / Docker
```

Web UI: http://localhost:8004 (log in with the token). Interactive API docs:
http://localhost:8000/docs (use **Authorize** with the token).

A failed workflow can be continued after fixing the cause:
`POST /workflows/<id>/retry` (all failed tasks) or `POST /tasks/<task_id>/retry`.

## Troubleshooting

- **401 Unauthorized**: the token is missing or wrong. `gleitzeit token` prints
  the one this machine uses; a client on another machine needs `api_key=`.
- **Workflow stays pending**: is everything running? `gleitzeit ps`;
  worker logs in `logs/`.
- **Redis not reachable**: `redis-cli ping`; `gleitzeit serve --redis-url ...`.
