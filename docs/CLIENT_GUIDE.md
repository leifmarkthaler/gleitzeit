# Gleitzeit Python Client Guide

**Version:** 0.0.12

Complete guide for using the Gleitzeit Python Client SDK.

> To **write and run workflows** in Python, the simpler way is workflows as
> functions (`@gleitzeit.task`, `@gleitzeit.workflow`, results by task id):
> [PYTHON_API.md](PYTHON_API.md). This guide covers the full client underneath -
> status, events, cancel, resume, replay, lineage, lists, metrics.

---

## Table of Contents

1. [Installation](#installation)
2. [Quick Start](#quick-start)
3. [Client Overview](#client-overview)
4. [Authentication](#authentication)
5. [Workflow Operations](#workflow-operations)
6. [Task Operations](#task-operations)
7. [WebSocket Monitoring](#websocket-monitoring)
8. [System Monitoring](#system-monitoring)
9. [Working with Dependencies](#working-with-dependencies)
10. [Error Handling](#error-handling)
11. [Best Practices](#best-practices)
12. [Examples](#examples)

---

## Installation

```bash
# Install Gleitzeit with client dependencies (from the repository root)
pip install -e .
```

---

## Quick Start

### Simple Workflow Submission

```python
import asyncio
from gleitzeit.client import GleitzeitClient

async def main():
    async with GleitzeitClient('http://localhost:8000') as client:
        # Define workflow
        workflow = {
            'name': 'Hello World',
            'tasks': [{
                'id': 'task1',
                'type': 'python',
                'params': {
                    'code': 'result = {"message": "Hello, World!"}'
                }
            }]
        }

        # Submit and wait
        response = await client.submit_workflow(workflow)
        print(f"Submitted: {response.workflow_id}")

        status = await client.wait_for_workflow(response.workflow_id, timeout=60)
        print(f"Status: {status.status}")

asyncio.run(main())
```

---

## Client Overview

### Architecture

The GleitzeitClient uses a modular mixin-based architecture:

```python
GleitzeitClient
├── AuthMixin          # The API token
├── RetryMixin         # Retry logic & error handling
├── WorkflowMixin      # Workflow operations
├── TaskMixin          # Task operations
├── MonitoringMixin    # Health checks & metrics
├── WebSocketMixin     # Real-time monitoring
└── BaseClient         # Core HTTP functionality
```

### Initialization

```python
from gleitzeit.client import GleitzeitClient

# Basic initialization: the API token is found automatically on the machine
# running Gleitzeit ($GLEITZEIT_API_TOKEN, gleitzeit.yaml or ~/.gleitzeit/api_token)
client = GleitzeitClient('http://localhost:8000')

# With custom configuration
client = GleitzeitClient(
    api_url='http://gleitzeit-host:8000',
    api_key='...',                # the API token (`gleitzeit token` prints it)
    timeout=30,                   # Request timeout in seconds
    pool_size=5,                  # Connection pool size
    retry_config={                # Custom retry configuration (all keys required)
        'max_retries': 3,
        'initial_delay': 1.0,
        'max_delay': 30.0,
        'exponential_base': 2,
        'jitter': True
    }
)
```

---

## Authentication

Every request carries the API token (`X-API-Key`). On the machine running
Gleitzeit the client finds it itself; elsewhere pass `api_key=`. A missing or
wrong token raises `AuthenticationError`. See
[API_AUTHENTICATION.md](api/API_AUTHENTICATION.md).

---

## Workflow Operations

### Submit Workflow

```python
workflow = {
    'name': 'Data Processing',
    'tasks': [{
        'id': 'process',
        'type': 'python',
        'params': {
            'code': '''
data = [1, 2, 3, 4, 5]
result = {"sum": sum(data), "count": len(data)}
'''
        }
    }]
}

response = await client.submit_workflow(workflow)
print(f"Workflow ID: {response.workflow_id}")
```

### Batch Submission

```python
workflows = [workflow1, workflow2, workflow3]

responses = await client.submit_workflows_batch(
    workflows,
    max_concurrent=5  # Submit up to 5 workflows concurrently
)

for response in responses:
    print(f"Submitted: {response.workflow_id}")
```

### Get Workflow Status

```python
status = await client.get_workflow_status(workflow_id)

print(f"Status: {status.status}")      # pending, running, completed, failed, cancelled
print(f"Submitted: {status.created_at}")
print(f"Completed at: {status.completed_at}")
print(f"Error: {status.error}")
```

### Wait for Completion (Polling)

```python
# Poll every 2 seconds, timeout after 5 minutes
final_status = await client.wait_for_workflow(
    workflow_id,
    timeout=300,
    poll_interval=2
)

if final_status.status == 'completed':
    print("✓ Workflow completed successfully")
elif final_status.status == 'failed':
    print("✗ Workflow failed")
```

### Cancel Workflow

```python
result = await client.cancel_workflow(workflow_id)
print(f"Cancelled: {result}")
```

### Add Tasks to a Running Workflow

```python
added = await client.add_tasks(workflow_id, [
    {"id": "report", "type": "python", "depends_on": ["fetch"],
     "params": {"code": "result = len(inputs['fetch'])"}},
], author="planner")
history = await client.get_workflow_history(workflow_id)    # v0, v1 (added by planner)
```

See [features/run_history.md](features/run_history.md).

### List Workflows

```python
# List workflow IDs (one page; offset= for the next one)
workflow_ids = await client.list_workflows(limit=100)

# Filter by status
completed = await client.list_workflows(status='completed', limit=50)
failed = await client.list_workflows(status='failed', limit=50)

# full_data=True returns the workflow data instead of just the IDs
workflows = await client.list_workflows(limit=20, full_data=True)
for wf in workflows:
    print(wf)
```

---

## Task Operations

### Get Task Details

Task endpoints use the task's internal ID (`task_id`). Get it from
`get_workflow_tasks()`, where `name` is the id you gave the task:

```python
tasks = await client.get_workflow_tasks(workflow_id)
task_id = next(t['task_id'] for t in tasks if t['name'] == 'process')

task = await client.get_task(task_id)              # raw dict
status = await client.get_task_status(task_id)     # TaskStatus object

print(f"Task: {status.task_id}")
print(f"Status: {status.status}")
print(f"Error: {status.error}")
```

### Get Task Result

```python
result = await client.get_task_result(task_id, workflow_id=workflow_id)
print(f"Result: {result}")
```

### Get Task Logs

```python
logs = await client.get_task_logs(task_id, workflow_id=workflow_id)
for log in logs:
    print(log)
```

### List Tasks

```python
# All tasks of a workflow (dicts with task_id, name, status, ...)
tasks = await client.get_workflow_tasks(workflow_id)
for task in tasks:
    print(f"{task['name']} ({task['task_id']}): {task.get('status')}")

# Task IDs across workflows, optionally filtered (full_data=True for the data)
task_ids = await client.list_tasks(status='failed', limit=100)

# Failed tasks of a workflow (TaskStatus objects)
failed_tasks = await client.get_failed_tasks(workflow_id)
```

### Attempts, Retry and Replay

```python
# Every attempt of a task (worker, times, status, error) and its input
attempts = await client.get_task_attempts(task_id)

# Continue a failed run in place: retry one failed task ...
await client.retry_task(task_id)

# ... or all failed tasks of the workflow (same as retry_workflow)
await client.retry_failed_tasks(workflow_id)

# Replay as a new, linked run (the original is not changed)
new_run = await client.replay_workflow(workflow_id, from_task='process')
single = await client.replay_task(task_id, params={'code': 'result = 1'})
lineage = await client.get_lineage(workflow_id)
```

See [features/replay.md](features/replay.md).

---

## WebSocket Monitoring

### Real-Time Workflow Monitoring

```python
import asyncio

async def main():
    async with GleitzeitClient() as client:
        workflow_id = "..."

        # Create completion event
        done = asyncio.Event()

        # Monitor with callbacks
        await client.wait_for_workflow_async(
            workflow_id,
            on_complete=lambda e: done.set(),
            on_failure=lambda e: print(f"Failed: {e}"),
            timeout=300
        )

        # Wait for completion
        await done.wait()
        print("✓ Workflow completed!")

asyncio.run(main())
```

### Stream Workflow Events

```python
async for event in client.stream_workflow_events(workflow_ids=[workflow_id]):
    print(f"Event: {event.get('event_type')}")
    print(f"Data: {event.get('data')}")

    if event.get('event_type') in ['workflow:completed', 'workflow:failed']:
        break
```

### Monitor Multiple Workflows

```python
workflow_ids = ['wf1', 'wf2', 'wf3']

summary = await client.watch_multiple_workflows(
    workflow_ids,
    on_workflow_complete=lambda wid, e: print(f"{wid} completed"),
    on_workflow_failed=lambda wid, e: print(f"{wid} failed"),
    timeout=600
)
print(summary)
```

### Task-Level Monitoring

```python
await client.wait_for_task_ws(
    task_id,
    workflow_id,
    on_complete=lambda e: print(f"Task completed: {e}"),
    on_failure=lambda e: print(f"Task failed: {e}"),
    timeout=60
)
```

---

## System Monitoring

### Health Checks

```python
# Basic health check
health = await client.health_check()          # dict
print(f"Status: {health['status']}")

# Detailed system health (SystemHealth object)
system_health = await client.get_system_health()
print(f"Redis: {system_health.redis_connected}")
print(f"Workers: {system_health.worker_count}")
```

### Worker Status

```python
workers = await client.get_workers_status()

for worker in workers:
    print(f"Worker: {worker.worker_type}-{worker.worker_id}")
    print(f"Status: {worker.status}")
    print(f"Tasks: {worker.tasks_processed}")
```

### System Metrics

```python
# Get system-wide metrics
metrics = await client.get_system_metrics()      # dict
print(metrics)

# Workflow and task metrics for a time range ("1h", "24h", "7d")
wf_metrics = await client.get_workflow_metrics(time_range='24h')
task_metrics = await client.get_task_metrics(time_range='1h')
```

### Queue Depths

```python
queues = await client.get_queue_depths()

for queue_name, depth in queues.items():
    print(f"{queue_name}: {depth} pending")
```

---

## Working with Dependencies

### Task Dependencies

Tasks can depend on the results of other tasks. Dependency results are passed via the `inputs` variable, keyed by the task ids you wrote (`${task_id.field}` references in params work too):

```python
workflow = {
    'name': 'Data Pipeline',
    'tasks': [
        {
            'id': 'fetch_data',
            'type': 'python',
            'params': {
                'code': '''
# Fetch data
data = [1, 2, 3, 4, 5]
result = {"data": data, "count": len(data)}
'''
            }
        },
        {
            'id': 'process_data',
            'type': 'python',
            'depends_on': ['fetch_data'],  # Depends on fetch_data
            'params': {
                'code': '''
# Access previous task result via inputs
fetch_result = inputs.get("fetch_data", {})
data = fetch_result.get("data", [])

# Process the data
processed = [x * 2 for x in data]
result = {"processed": processed, "sum": sum(processed)}
'''
            }
        },
        {
            'id': 'save_results',
            'type': 'python',
            'depends_on': ['process_data'],
            'params': {
                'code': '''
# Access process_data result
process_result = inputs.get("process_data", {})
print(f"Saving results: {process_result}")
result = {"status": "saved", "data": process_result}
'''
            }
        }
    ]
}
```

**Important:** Use `inputs` variable to access dependency results, not `dependencies`.

### Parallel Tasks with Aggregation

```python
workflow = {
    'name': 'Parallel Processing',
    'tasks': [
        {
            'id': 'task_a',
            'type': 'python',
            'params': {
                'code': 'result = {"value": 10}'
            }
        },
        {
            'id': 'task_b',
            'type': 'python',
            'params': {
                'code': 'result = {"value": 20}'
            }
        },
        {
            'id': 'task_c',
            'type': 'python',
            'params': {
                'code': 'result = {"value": 30}'
            }
        },
        {
            'id': 'combine',
            'type': 'python',
            'depends_on': ['task_a', 'task_b', 'task_c'],
            'params': {
                'code': '''
# Combine results from all three parallel tasks
result_a = inputs.get("task_a", {})
result_b = inputs.get("task_b", {})
result_c = inputs.get("task_c", {})

total = result_a.get("value", 0) + result_b.get("value", 0) + result_c.get("value", 0)
result = {"total": total}  # Should be 60
'''
            }
        }
    ]
}
```

---

## Error Handling

### Automatic Retries

The client automatically retries failed *requests* (network errors, timeouts,
HTTP 5xx) with exponential backoff; 4xx answers are not retried:

```python
client = GleitzeitClient(
    retry_config={
        'max_retries': 3,
        'initial_delay': 1.0,
        'max_delay': 30.0,
        'exponential_base': 2,
        'jitter': True
    }
)
```

This is separate from task retries in a workflow (`retry:` on a task): only
transient errors (network errors, timeouts, HTTP 5xx, lost task attempts) are
retried there; an exception in task code fails the task at once.

### Exception Handling

```python
from gleitzeit.client import AuthenticationError, AuthorizationError

try:
    response = await client.submit_workflow(workflow)
except AuthenticationError:
    print("API token missing or wrong - see `gleitzeit token`")
except AuthorizationError:
    print("Not authorized to perform this action")
except asyncio.TimeoutError:
    print("Request timed out")
except Exception as e:
    print(f"Error: {e}")
```

### Workflow Failures

```python
status = await client.wait_for_workflow(workflow_id, timeout=300)

if status.status == 'failed':
    # Get failed tasks
    failed_tasks = await client.get_failed_tasks(workflow_id)

    for task in failed_tasks:
        print(f"Task {task.task_id} failed: {task.error}")

        # Get detailed logs
        logs = await client.get_task_logs(task.task_id)
        print(logs)

    # After fixing the cause: continue the run in place
    await client.retry_workflow(workflow_id)
```

---

## Best Practices

### 1. Use Context Managers

Always use `async with` for automatic connection management:

```python
async with GleitzeitClient() as client:
    # Client automatically connects and closes
    response = await client.submit_workflow(workflow)
```

### 2. Handle Timeouts Appropriately

Set timeouts based on expected workflow duration:

```python
# Long-running workflow
status = await client.wait_for_workflow(
    workflow_id,
    timeout=3600,  # 1 hour
    poll_interval=10  # Check every 10 seconds
)
```

### 3. Use WebSockets for Real-Time Monitoring

WebSockets are more efficient than polling for monitoring:

```python
# Good: WebSocket monitoring
await client.wait_for_workflow_async(workflow_id, on_complete=...)

# Less efficient: Polling
await client.wait_for_workflow(workflow_id, poll_interval=2)
```

### 4. Batch Operations for Scale

Use batch operations when submitting multiple workflows:

```python
# Submit 100 workflows efficiently
responses = await client.submit_workflows_batch(
    workflows,
    max_concurrent=10
)
```

### 5. Access Dependencies via `inputs`

Always use `inputs` to access task dependency results:

```python
# ✓ Correct
prev_result = inputs.get("previous_task", {})

# ✗ Wrong (deprecated)
prev_result = dependencies.get("previous_task", {})
```

---

## Examples

### Example 1: Simple REST API Usage (No SDK)

```python
import requests

API_URL = "http://localhost:8000"
TOKEN = "..."  # `gleitzeit token` prints it
HEADERS = {"X-API-Key": TOKEN}

# Submit workflow
workflow = {
    "name": "Simple Task",
    "tasks": [{
        "id": "task1",
        "type": "python",
        "params": {
            "code": "result = 2 + 2"
        }
    }]
}

response = requests.post(
    f"{API_URL}/workflows/submit",
    json={"workflow": workflow},
    headers=HEADERS
)

workflow_id = response.json()["workflow_id"]
print(f"Submitted: {workflow_id}")

# Check status
status_response = requests.get(f"{API_URL}/workflows/{workflow_id}", headers=HEADERS)
status = status_response.json()

print(f"Status: {status['state']['status']}")
```

### Example 2: Data Processing Pipeline

```python
import asyncio
from gleitzeit.client import GleitzeitClient

async def data_pipeline():
    async with GleitzeitClient() as client:
        workflow = {
            'name': 'ETL Pipeline',
            'tasks': [
                {
                    'id': 'extract',
                    'type': 'python',
                    'params': {
                        'code': '''
import json
# Simulate data extraction
data = [
    {"id": 1, "value": 100},
    {"id": 2, "value": 200},
    {"id": 3, "value": 300}
]
result = {"records": data, "count": len(data)}
'''
                    }
                },
                {
                    'id': 'transform',
                    'type': 'python',
                    'depends_on': ['extract'],
                    'params': {
                        'code': '''
# Get extracted data
extract_result = inputs.get("extract", {})
records = extract_result.get("records", [])

# Transform: double all values
transformed = [
    {**record, "value": record["value"] * 2}
    for record in records
]
result = {"transformed": transformed}
'''
                    }
                },
                {
                    'id': 'load',
                    'type': 'python',
                    'depends_on': ['transform'],
                    'params': {
                        'code': '''
# Get transformed data
transform_result = inputs.get("transform", {})
data = transform_result.get("transformed", [])

# Simulate loading to database
print(f"Loading {len(data)} records...")
for record in data:
    print(f"  Record {record['id']}: {record['value']}")

result = {"loaded_count": len(data), "status": "success"}
'''
                    }
                }
            ]
        }

        # Submit workflow
        response = await client.submit_workflow(workflow)
        print(f"✓ Submitted ETL pipeline: {response.workflow_id}")

        # Wait for completion with WebSocket
        done = asyncio.Event()

        await client.wait_for_workflow_async(
            response.workflow_id,
            on_complete=lambda e: done.set(),
            on_failure=lambda e: print(f"Pipeline failed: {e}"),
            timeout=300
        )

        await done.wait()

        # Get final status
        status = await client.get_workflow_status(response.workflow_id)
        print(f"✓ Pipeline completed: {status.status}")

        # Get load task result
        tasks = await client.get_workflow_tasks(response.workflow_id)
        load_task = next((t for t in tasks if t.get('name') == 'load'), None)
        if load_task:
            result = await client.get_task_result(load_task['task_id'])
            print(f"✓ Loaded {result['loaded_count']} records")

asyncio.run(data_pipeline())
```

### Example 3: Stress Testing

```python
import asyncio
import time
from gleitzeit.client import GleitzeitClient

async def stress_test(num_workflows=1000):
    async with GleitzeitClient() as client:
        # Define simple workflow
        workflow = {
            'name': 'Stress Test',
            'tasks': [{
                'id': 'calc',
                'type': 'python',
                'params': {
                    'code': 'result = sum(range(100))'
                }
            }]
        }

        # Create batch of workflows
        workflows = [workflow] * num_workflows

        # Submit batch
        print(f"Submitting {num_workflows} workflows...")
        start = time.time()

        responses = await client.submit_workflows_batch(
            workflows,
            max_concurrent=50
        )

        elapsed = time.time() - start
        print(f"✓ Submitted {len(responses)} workflows in {elapsed:.2f}s")
        print(f"  Rate: {len(responses)/elapsed:.0f} workflows/second")

asyncio.run(stress_test(1000))
```

---

## API Reference

### Client Methods

#### Workflow Operations
- `submit_workflow(workflow, workflow_id=None, priority=None, metadata=None) -> WorkflowResponse`
- `submit_workflows_batch(workflows, max_concurrent=5) -> List[WorkflowResponse]`
- `get_workflow(workflow_id) -> dict`
- `get_workflow_status(workflow_id) -> WorkflowStatus`
- `get_workflow_tasks(workflow_id) -> List[dict]`
- `add_tasks(workflow_id, tasks, author=None) -> dict` - add tasks to a running workflow ([docs/features/run_history.md](features/run_history.md))
- `get_workflow_history(workflow_id, verify=False) -> List[dict] | dict` - its versions
- `get_workflow_graph(workflow_id, version=None) -> dict` - its tasks at a version
- `cancel_workflow(workflow_id) -> dict`
- `cancel_workflows_batch(workflow_ids, max_concurrent=5) -> List[dict]`
- `retry_workflow(workflow_id) -> dict` - resume a failed run in place
- `replay_workflow(workflow_id, from_task=None, workflow=None) -> dict` - new linked run
- `get_lineage(workflow_id) -> dict`
- `list_workflows(limit=100, offset=0, status=None, full_data=False) -> List[str] | List[dict]`
- `wait_for_workflow(workflow_id, timeout=None, poll_interval=2) -> WorkflowStatus`

#### Task Operations
- `get_task(task_id, workflow_id=None) -> dict`
- `get_task_status(task_id, workflow_id=None) -> TaskStatus`
- `get_task_result(task_id, workflow_id=None) -> Any`
- `get_task_logs(task_id, workflow_id=None) -> List`
- `get_task_events(task_id) -> List[dict]`
- `get_task_attempts(task_id) -> dict`
- `get_task_dependencies(task_id, workflow_id) -> List[str]`
- `get_task_dependents(task_id, workflow_id) -> List[str]`
- `cancel_task(task_id, workflow_id=None) -> dict` - the task only; the run continues (dependents follow their join rules)
- `retry_task(task_id, workflow_id=None) -> dict`
- `retry_failed_tasks(workflow_id) -> dict`
- `replay_task(task_id, params=None) -> dict`
- `list_tasks(limit=100, offset=0, status=None, workflow_id=None, full_data=False) -> List`
- `get_failed_tasks(workflow_id) -> List[TaskStatus]`
- `wait_for_task(task_id, workflow_id=None, timeout=None, poll_interval=2) -> TaskStatus`

#### WebSocket Operations
- `wait_for_workflow_async(workflow_id, on_event=None, on_complete=None, on_failure=None, on_task_complete=None, timeout=None) -> asyncio.Task`
- `wait_for_task_ws(task_id, workflow_id, on_complete=None, on_failure=None, timeout=None) -> dict`
- `stream_workflow_events(workflow_ids=None, task_ids=None) -> AsyncIterator[dict]`
- `watch_multiple_workflows(workflow_ids, on_workflow_complete=None, on_all_complete=None, on_workflow_failed=None, timeout=None) -> dict`
- `monitor_all_workflows(on_workflow_start=None, on_workflow_complete=None, on_task_event=None, duration=None)`
- `get_workflow_events_history(workflow_id, event_types=None, limit=100) -> List[dict]`
- `get_connection_stats() -> dict`

#### Monitoring Operations
- `health_check() -> dict`
- `get_system_health() -> SystemHealth`
- `get_workers_status() -> List[WorkerStatus]`
- `get_system_metrics() -> dict`
- `get_workflow_metrics(time_range="1h") -> dict`
- `get_task_metrics(time_range="1h") -> dict`
- `get_queue_depths() -> Dict[str, int]`
- `get_redis_info() -> dict`
- `get_resource_usage() -> dict`
- `get_configuration() -> dict`
- `check_api_version() -> str`

---

## Additional Resources

- **API Documentation:** [docs/api/QUICK_START.md](api/QUICK_START.md)
- **WebSocket Guide:** [docs/python-client-websocket-examples.md](python-client-websocket-examples.md)
- **Authentication:** [docs/api/API_AUTHENTICATION.md](api/API_AUTHENTICATION.md)
- **Replay, attempts, lineage:** [docs/features/replay.md](features/replay.md)
- **Examples:** [examples/](../examples/)
- **Test Examples:** [tests/client/](../tests/client/)

---

## Support

- **GitHub Issues:** Report bugs and request features
- **Documentation:** `/docs/`
- **Examples:** `/examples/` and `/tests/client/`

---

**Version:** 0.0.12
