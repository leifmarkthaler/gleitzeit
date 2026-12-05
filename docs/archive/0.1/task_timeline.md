# Task-Specific Timeline Documentation

## Overview

Gleitzeit provides granular task-level event tracking that enables detailed visibility into individual task execution within workflows. This feature is essential for debugging, performance analysis, and building UI dashboards that show task-specific execution details.

## Core Features

### Task Timeline Retrieval

Get all events related to a specific task within a workflow. Events are stored under the task's internal id (the UUID the WorkflowLoader assigns; the id you wrote in the workflow is the task's `key`). `GET /workflows/{id}/tasks` lists each task's internal `task_id` with its `name` (the `name` you gave, else your id).

```python
from gleitzeit.core.event_store import EventStore

event_store = EventStore(redis_client)

# Get timeline for a specific task
events = await event_store.get_task_timeline(
    workflow_id="payment_flow_123",
    task_id="3f2c9a1e-..."   # internal task id
)

# Returns list of WorkflowEvent objects for this task
for event in events:
    print(f"[{event.timestamp}] {event.event_type}: {event.data}")
```

### Task Execution Details

Get comprehensive execution information for a task:

```python
# Get detailed task execution info
details = await event_store.get_task_execution_details(
    workflow_id="payment_flow_123",
    task_id="3f2c9a1e-..."
)

# Returns dictionary with:
# - Status (completed/failed/skipped/blocked/unknown)
# - Timing (start_time, end_time, duration_ms)
# - Execution details (protocol, execution_id, handler_id)
# - Results or errors
# - retry_count (number of resumes that retried the task, see below)
# - Complete event history
```

## Data Structure

### Task Timeline Events

The `get_task_timeline()` method reads the run's Redis event stream (events of level IMPORTANT and above; INFO events such as `TIMER_CREATED` or `TASK_WAITING` are not included) and returns events that:
1. Have `task_id` matching the requested task
2. Are workflow-level events that reference the task in their data:
   - `failed_tasks` - Task failed in workflow
   - `completed_tasks` - Task completed in workflow
   - `skipped_tasks` - Task was skipped
   - `blocked_tasks` - Task was blocked
   - `retried_tasks` - Task was retried by a resume (`WORKFLOW_RESUMED`)

For an archived run the stream is no longer in Redis; use `GET /tasks/{id}/events`, which reads the events from the archive manifest.

### Task Execution Details Structure

```python
{
    'task_id': '3f2c9a1e-...',
    'workflow_id': 'payment_flow_123',
    'status': 'completed',  # completed/failed/skipped/blocked/unknown
    'start_time': '2024-01-20T10:30:00.123',
    'end_time': '2024-01-20T10:30:01.456',
    'duration_ms': 1333.0,
    'execution_id': 'exec_abc123',
    'protocol': 'python/v1',
    'handler_id': 'python-handler',
    'worker_id': 'worker_001',
    'result': {'payment_id': 'pay_123', 'status': 'success'},
    'error': None,
    'skip_reason': None,
    'validation_task': None,
    'retry_count': 0,
    'is_validation': False,
    'events': [
        {
            'timestamp': '2024-01-20T10:30:00.123',
            'type': 'task:started',
            'data': {...}
        },
        # ... more events
    ]
}
```

## Viewing a Task Timeline

There is no CLI command for task timelines. Use the API (needs the API token header) or the task page in the web UI:

```bash
# Events of a single task (live runs from Redis, archived runs from the archive manifest)
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/tasks/<task_id>/events

# Log entries of the task (taken from its workflow's logs)
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/tasks/<task_id>/logs

# Recorded input and every attempt of the task
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/tasks/<task_id>/attempts
```

Example of the information shown:
```
📊 Task Execution Details
============================================================
Task: process_payment
Workflow ID: payment_flow_123
Status: COMPLETED
Protocol: python/v1
Execution ID: exec_abc123

⏱️  Timing:
  Started: 2024-01-20T10:30:00.123
  Ended: 2024-01-20T10:30:01.456
  Duration: 1333.0ms

✅ Result:
  {
    "payment_id": "pay_123",
    "status": "success",
    "amount": 100
  }

📜 Event History (5 events):
  [2024-01-20T10:30:00.000] ⏳ task:ready
  [2024-01-20T10:30:00.123] 🚀 task:started
  [2024-01-20T10:30:01.456] ✅ task:completed
```

## Use Cases

### 1. Debugging Task Failures

Understand why a specific task failed:

```python
details = await event_store.get_task_execution_details(workflow_id, task_id)

if details['status'] == 'failed':
    print(f"Task failed with error: {details['error']}")
    print(f"Failed at: {details['end_time']}")
    print(f"Worker: {details['worker_id']}")

    # Check if it was retried by a resume (automatic retries of transient
    # errors are attempts - see get_task_attempts())
    if details['retry_count'] > 0:
        print(f"Task was retried {details['retry_count']} times")
```

### 2. Performance Analysis

Analyze task execution duration:

```python
details = await event_store.get_task_execution_details(workflow_id, task_id)

if details['duration_ms']:
    if details['duration_ms'] > 5000:  # Tasks taking > 5 seconds
        print(f"Slow task detected: {task_id}")
        print(f"Duration: {details['duration_ms']}ms")
        print(f"Protocol: {details['protocol']}")
```

### 3. Validation Flow Analysis

Understand XOR patterns and validation decisions:

```python
details = await event_store.get_task_execution_details(workflow_id, task_id)

if details['status'] == 'skipped':
    print(f"Task skipped due to: {details['skip_reason']}")
    print(f"Validation task: {details['validation_task']}")

    # Get validation task details
    val_details = await event_store.get_task_execution_details(
        workflow_id,
        details['validation_task']
    )
    print(f"Validation result: {val_details['result']}")
```

### 4. UI Dashboard Integration

Build task execution views for web interfaces:

```python
from fastapi import FastAPI, HTTPException
from typing import Dict, Any

app = FastAPI()

@app.get("/api/workflows/{workflow_id}/tasks/{task_id}/timeline")
async def get_task_timeline_api(workflow_id: str, task_id: str) -> Dict[str, Any]:
    """API endpoint for task timeline"""
    event_store = EventStore(redis_client)

    # Get timeline events
    timeline = await event_store.get_task_timeline(workflow_id, task_id)

    # Get execution details
    details = await event_store.get_task_execution_details(workflow_id, task_id)

    if details['status'] == 'unknown':
        raise HTTPException(status_code=404, detail="Task not found")

    return {
        "task_id": task_id,
        "workflow_id": workflow_id,
        "status": details['status'],
        "duration_ms": details['duration_ms'],
        "start_time": details['start_time'],
        "end_time": details['end_time'],
        "result": details['result'],
        "error": details['error'],
        "events": [
            {
                "timestamp": event.timestamp,
                "type": event.event_type.value,
                "data": event.data
            }
            for event in timeline
        ],
        "retry_count": details['retry_count'],
        "is_validation": details['is_validation']
    }

@app.get("/api/workflows/{workflow_id}/tasks/{task_id}/status")
async def get_task_status_api(workflow_id: str, task_id: str) -> Dict[str, Any]:
    """Lightweight endpoint for task status only"""
    event_store = EventStore(redis_client)

    details = await event_store.get_task_execution_details(workflow_id, task_id)

    return {
        "task_id": task_id,
        "status": details['status'],
        "duration_ms": details['duration_ms'],
        "is_running": details['status'] == 'started'
    }
```

### 5. Attempts and Replays

Every attempt of a task (and the input it received) is recorded. In a replay run, tasks that were not run again carry `reused_from`:

```python
record = await client.get_task_attempts(task_id)

for attempt in record["attempts"]:
    print(attempt["attempt"], attempt["status"], attempt.get("error"))

if record["reused_from"]:
    # Result taken from the original run, task was not executed
    print(f"Reused from {record['reused_from']}")   # "<workflow>/<task>"
```

See [Replay, attempts and lineage](../../features/replay.md).

## Event Types for Tasks

Tasks can have the following events in their timeline:

| Event Type | Description | Key Data |
|------------|-------------|----------|
| `TASK_READY` | Task dependencies satisfied | `is_initial`, `triggered_by` |
| `TASK_STARTED` | Execution began | `protocol`, `execution_id`, `handler_id` |
| `TASK_COMPLETED` | Successfully finished | `result`, `worker_id` |
| `TASK_FAILED` | Execution failed | `error`, `worker_id` |
| `TASK_SKIPPED` | Skipped due to validation | `reason`, `validation_task` |
| `TASK_CANCELLED` | Blocked by validation | `reason`, `validation_task` |
| `TIMER_FIRED` | Timer expired | `timer_type`, `wake_time`, `fired_at` |
| `WORKFLOW_RESUMED` | Failed workflow resumed in place via retry | `retried_tasks`, `unblocked_tasks`, `dispatched_tasks` |

## Advanced Features

### Filtering Task Events

Get only specific event types for a task:

```python
# Get all events for the task
all_events = await event_store.get_task_timeline(workflow_id, task_id)

# Filter for specific types
failure_events = [
    e for e in all_events
    if e.event_type in [EventType.TASK_FAILED, EventType.TASK_CANCELLED]
]

# Get only execution events
execution_events = [
    e for e in all_events
    if e.event_type in [EventType.TASK_STARTED, EventType.TASK_COMPLETED]
]
```

### Task Comparison Across Workflows

Compare the same task across different workflow runs. Every run gets new internal task ids, so look the task up by its name (stored as `key` in each run's definition):

```python
from gleitzeit.core.workflow_state import get_workflow_definition

async def compare_task_performance(task_key: str, workflow_ids: List[str]):
    """Compare task performance across multiple workflow runs"""
    results = []

    for workflow_id in workflow_ids:
        definition = await get_workflow_definition(redis_client, workflow_id) or {}
        task_id = next((t['id'] for t in definition.get('tasks', []) if t.get('key') == task_key), None)
        if not task_id:
            continue
        details = await event_store.get_task_execution_details(workflow_id, task_id)
        if details['status'] != 'unknown':
            results.append({
                'workflow': workflow_id,
                'duration_ms': details['duration_ms'],
                'status': details['status'],
                'retry_count': details['retry_count']
            })

    # Analyze results
    durations = [r['duration_ms'] for r in results if r['duration_ms']]
    if durations:
        avg_duration = sum(durations) / len(durations)
        max_duration = max(durations)
        min_duration = min(durations)

        print(f"Task '{task_key}' performance across {len(results)} workflows:")
        print(f"  Average duration: {avg_duration:.2f}ms")
        print(f"  Min/Max: {min_duration:.2f}ms / {max_duration:.2f}ms")
```

### Real-time Task Monitoring

Monitor task execution in real-time (useful for long-running tasks):

```python
async def monitor_task_execution(workflow_id: str, task_id: str):
    """Poll task status until completion"""
    import asyncio

    while True:
        details = await event_store.get_task_execution_details(workflow_id, task_id)

        if details['status'] in ['completed', 'failed', 'skipped', 'blocked']:
            print(f"Task finished with status: {details['status']}")
            if details['duration_ms']:
                print(f"Duration: {details['duration_ms']}ms")
            break

        elif details['status'] == 'started':
            elapsed = calculate_elapsed(details['start_time'])
            print(f"Task running for {elapsed}ms...")

        else:
            print(f"Task status: {details['status']}")

        await asyncio.sleep(1)  # Poll every second
```

## Integration with Event Monitor

Task timelines integrate with the system-wide event monitor:

```python
from gleitzeit.core.event_monitor import EventMonitor

monitor = EventMonitor(redis_client)

# Find all instances of a task across all workflows
all_task_events = await monitor.get_event_centric_timeline(
    event_types=[EventType.TASK_STARTED, EventType.TASK_COMPLETED],
    limit=1000,
    time_window=timedelta(hours=1)
)

# Filter for a specific (internal) task id - task names are not part of the
# event, use the run's stored definition to map `key` -> id
task_instances = [
    e for e in all_task_events
    if e.task_id == task_id
]
```

## Performance Considerations

- **Timeline Retrieval**: O(n) where n is events in workflow (filtered in-memory)
- **Detail Extraction**: Single pass through task events
- **Duration Calculation**: Automatic, based on start/end timestamps
- **Storage**: No additional storage beyond existing event stream (moved into the archive manifest when the run is archived)

## Best Practices

1. **Use Task Details for UI**: The `get_task_execution_details()` method provides everything needed for UI display in a single call

2. **Cache for Completed Tasks**: Task details for completed workflows can be cached as they won't change

3. **Monitor Long-Running Tasks**: Use timeline to detect stuck or slow tasks

4. **Correlate with Logs**: Use `execution_id` to correlate with application logs

5. **Track Validation Patterns**: Use task timelines to understand XOR pattern execution

## Troubleshooting

### Task Not Found

If `get_task_execution_details()` returns status 'unknown':
- Verify the workflow_id and task_id are correct
- Check if events are being properly emitted by workers
- Ensure the Redis stream hasn't been trimmed, and that the run has not been archived (then its stream is gone from Redis; use `GET /tasks/{id}/events`)

### Missing Duration

If `duration_ms` is None:
- Task may not have completed (check status)
- Task may have been skipped before starting
- Timestamp parsing may have failed (check event timestamps)

### Incorrect Retry Count

If retry count seems wrong:
- `retry_count` counts only WORKFLOW_RESUMED events with the task in their `retried_tasks` list; automatic retries of transient errors are not counted
- Use `get_task_attempts()` for the recorded attempts of the task

## Future Enhancements

- **Task Metrics Aggregation**: Average duration, success rate per task type
- **Task Dependencies Visualization**: Show upstream/downstream tasks
- **Task Performance Alerts**: Notify when tasks exceed duration thresholds

## Conclusion

Task-specific timelines provide granular visibility into individual task execution within workflows. This feature is essential for debugging, performance optimization, and building rich user interfaces that show detailed task execution information.