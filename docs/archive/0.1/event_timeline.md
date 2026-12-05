# Event Timeline Documentation

## Overview

Gleitzeit provides comprehensive event tracking for workflow execution, enabling full visibility into what happens during workflow runs. Every significant state change is captured as an event, creating a complete timeline that can be viewed and analyzed.

## Event Types

### Workflow Events

| Event | When Emitted | Data Captured |
|-------|--------------|---------------|
| `WORKFLOW_STARTED` | Workflow submission accepted | worker_id, timestamp |
| `WORKFLOW_COMPLETED` | All tasks finished successfully | completed_tasks, skipped_tasks, blocked_tasks |
| `WORKFLOW_FAILED` | Workflow failed (has failed/blocked tasks) | failed_tasks, blocked_tasks, status |
| `WORKFLOW_CANCELLED` | Workflow cancelled | reason, tasks_cancelled |

### Task Lifecycle Events

| Event | When Emitted | Data Captured |
|-------|--------------|---------------|
| `TASK_READY` | Dependencies satisfied | is_initial, triggered_by, dependencies |
| `TASK_STARTED` | Execution begins | protocol, handler_id, execution_id |
| `TASK_COMPLETED` | Task succeeds | result, handler_id, worker_id |
| `TASK_FAILED` | Task fails | error, worker_id |
| `TASK_SKIPPED` | Validation causes skip | reason, validation_task, on_failure |
| `TASK_CANCELLED` | Task blocked by validation (`on_failure: block`; there is no separate blocked event) | reason, validation_task, on_failure, status |

### Special Events

| Event | When Emitted | Data Captured |
|-------|--------------|---------------|
| `TIMER_CREATED` | Timer task starts sleeping (level INFO) | timer_type, wake_time, duration_seconds |
| `TIMER_FIRED` | Timer expired, task woken | timer_type, wake_time, fired_at |
| `TASK_WAITING` | Signal task waiting (level INFO) | signal_name, signal_type, timeout |
| `SIGNAL_SENT` / `SIGNAL_RECEIVED` / `SIGNAL_TIMEOUT` | Signal sent, delivered to a waiter, or wait timed out | signal details |
| `WORKFLOW_RESUMED` | Failed workflow resumed in place (`POST /workflows/{id}/retry` or `POST /tasks/{id}/retry`) | retried_tasks, unblocked_tasks, dispatched_tasks |
| `WORKFLOW_REPLAYED` | A replay (new linked run) was started; written to the original's timeline | replay_id, from_task, definition_changed, rerun, reused |

## Event Levels

Events are categorized by importance:

- **CRITICAL** - State changes (started, completed, failed)
- **IMPORTANT** - Task ready, skipped, blocked
- **INFO** - General information (timer created, signal waiting)
- **DETAIL** - Parameter resolution, validation checks
- **DEBUG** - Internal state, timing details

## Viewing the Timeline

There is no CLI command for timelines. Use the API, the Python client, or the web UI.

### API

Both endpoints need the API token header:

```bash
# Timeline of a workflow (workflow and task events), newest first.
# limit: at most this many (the last 100 events are read); event_types: comma-separated filter
curl -H "X-API-Key: $(gleitzeit token)" \
  "http://localhost:8000/workflows/<workflow_id>/events?limit=50&event_types=task:completed,task:failed"

# Events of a single task (internal task id)
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/tasks/<task_id>/events
```

For an archived run both endpoints read the events from the run's archive manifest and add `"archived": true` to the response.

### Python Client

```python
async with GleitzeitClient() as client:
    events = await client.get_workflow_events_history(
        workflow_id, event_types=["task:completed", "task:failed"], limit=50)
    task_events = await client.get_task_events(task_id)
```

### Web UI

The workflow and task pages show the timeline.

### Example Timeline

```
Timeline for workflow payment_flow_123:
================================================================================
[2024-01-20T10:30:00.123] 🏁 Workflow STARTED
[2024-01-20T10:30:00.234] ⏳ Task get_payment_info READY
    Initial task (no dependencies)
[2024-01-20T10:30:00.345] 🚀 Task get_payment_info STARTED
    Protocol: python/v1
    Execution ID: exec_abc123def456
[2024-01-20T10:30:00.567] ✅ Task get_payment_info COMPLETED
    Result: {"payment_type": "credit_card", "amount": 100}
[2024-01-20T10:30:00.678] ⏳ Task validate_credit_card READY
    Triggered by: get_payment_info
[2024-01-20T10:30:00.789] 🚀 Task validate_credit_card STARTED
    Protocol: validation/v1
[2024-01-20T10:30:00.890] ✅ Task validate_credit_card COMPLETED
    Result: {"valid": true}
[2024-01-20T10:30:00.901] ⏳ Task validate_paypal READY
    Triggered by: get_payment_info
[2024-01-20T10:30:01.012] 🚀 Task validate_paypal STARTED
    Protocol: validation/v1
[2024-01-20T10:30:01.123] ✅ Task validate_paypal COMPLETED
    Result: {"valid": false, "on_failure": "skip"}
[2024-01-20T10:30:01.234] ⏳ Task process_credit_card READY
    Triggered by: validate_credit_card
[2024-01-20T10:30:01.345] 🚀 Task process_credit_card STARTED
[2024-01-20T10:30:01.567] ✅ Task process_credit_card COMPLETED
[2024-01-20T10:30:01.678] ⏭️  Task process_paypal SKIPPED
    Reason: Validation validate_paypal returned false
    Validation: validate_paypal
[2024-01-20T10:30:01.789] 🎉 Workflow COMPLETED
    Completed: 5 tasks
    Skipped: 1 tasks
================================================================================
Summary:
  Total events: 15
  Tasks started: 5
  Tasks completed: 5
  Tasks skipped: 1
  Validation tasks: 2
```

## Programmatic Access

### Python API

`EventStore` reads the Redis event stream only; for archived runs use the API (or `gleitzeit.core.archive`).

```python
from gleitzeit.core.event_store import EventStore, EventLevel
from gleitzeit.core.events import EventType

# Initialize event store
event_store = EventStore(redis_client)

# Get complete timeline
timeline = await event_store.get_timeline(
    workflow_id='payment_flow_123',
    min_level=EventLevel.IMPORTANT
)

# Get specific events
timeline = await event_store.get_timeline(
    workflow_id='payment_flow_123',
    event_types=[EventType.TASK_FAILED, EventType.TASK_SKIPPED]
)

# Get execution order (internal task ids; the task names are the tasks' `key`
# in the stored definition)
task_order = await event_store.get_task_execution_order('payment_flow_123')

# Get execution summary
summary = await event_store.get_execution_summary('payment_flow_123')
# Returns: {
#   'start_time': '2024-01-20T10:30:00',
#   'end_time': '2024-01-20T10:30:01',
#   'tasks_completed': 5,
#   'tasks_skipped': 1,
#   'validation_tasks': 2
# }
```

## Event Storage

### Redis Streams

Events are stored in Redis streams with automatic trimming:

```
Key: {shard:N}:events:{workflow_id}
Max Length: 10,000 events per workflow (approximate trimming)
```

No TTL is set on the stream. Retention comes from the archive: when a finished run is archived (after `archive.keep_in_redis_days`: completed 7 days, failed/cancelled 30 by default), its events are written into the run's archive manifest and the stream is removed from Redis. See [Archive](../../features/archive.md).

### Configuration

```python
# In worker initialization
event_store = EventStore(redis_client, config={
    'max_events_per_workflow': 10000,    # Maximum events to keep per stream
    'batch_size': 100                    # Batch size for retrieval
})
```

(`event_ttl_seconds` is still accepted but not applied.)

## Use Cases

### 1. Debugging Workflow Execution

View the exact sequence of events to understand why a workflow behaved unexpectedly:

```python
# See what happened, focusing on failures
timeline = await event_store.get_timeline(
    workflow_id='failed_workflow_123',
    event_types=[EventType.TASK_FAILED, EventType.TASK_SKIPPED, EventType.TASK_CANCELLED]
)
```

### 2. Performance Analysis

Analyze task timing to identify bottlenecks:

```python
timeline = await event_store.get_timeline(workflow_id)

for i, event in enumerate(timeline):
    if event.event_type == EventType.TASK_STARTED:
        # Find corresponding completion
        for j, end_event in enumerate(timeline[i:]):
            if (end_event.task_id == event.task_id and
                end_event.event_type == EventType.TASK_COMPLETED):
                duration = parse_time(end_event.timestamp) - parse_time(event.timestamp)
                print(f"Task {event.task_id}: {duration}ms")
                break
```

### 3. Audit Trail

Events provide an immutable audit log:

```python
# Get all state changes
audit_events = await event_store.get_timeline(
    workflow_id=workflow_id,
    min_level=EventLevel.CRITICAL  # Only state changes
)

for event in audit_events:
    print(f"{event.timestamp}: {event.event_type} - {event.task_id or 'workflow'}")
```

### 4. XOR Pattern Visibility

See how conditional execution patterns played out (workflow page in the web UI, or `GET /workflows/{id}/events`):

```
# The timeline shows which path was taken:
# ✅ Task validate_credit_card COMPLETED - Result: {"valid": true}
# ✅ Task validate_paypal COMPLETED - Result: {"valid": false}
# ⏭️ Task process_paypal SKIPPED - Validation: validate_paypal
```

## Comparing Executions

There is no built-in diff command. To compare two runs, fetch both timelines (or use `event_store.get_task_execution_order()` / `get_execution_summary()`) and compare them yourself.

## Replay

Replay does not re-run events from the stream. A replay is a new run linked to the original, planned from the stored definition and results; it is recorded as a `workflow:replayed` event in the original's timeline. See [Replay, attempts and lineage](../../features/replay.md).

## Best Practices

1. **Use Appropriate Levels** - Emit CRITICAL for state changes, IMPORTANT for decisions
2. **Include Context** - Add relevant data to events for debugging
3. **Structured Data** - Use consistent event data formats
4. **Retention Policy** - Set `archive.keep_in_redis_days` and the archive storage based on compliance/debugging needs
5. **Query Optimization** - Filter by level and type for performance

## Architecture & Scalability

### Stateless Design Maintained

The event system maintains Gleitzeit's stateless architecture:

- **Workers remain stateless** - Events are fire-and-forget writes to Redis
- **No inter-worker communication** - Events don't create dependencies
- **No state accumulation** - Workers hold nothing between messages
- **Pure computation** - Parameters still resolved on-demand

See [Stateless Event Architecture](stateless_event_architecture.md) for detailed analysis.

### Scalability Preserved

Events don't affect horizontal scaling:

```yaml
# Scale identically with or without events
task_execution_worker:
  replicas: 100  # Each emits events independently

# No coordination needed between workers
```

Key properties:
- **Append-only operations** - O(1) complexity
- **Sharded by workflow** - Events follow task sharding
- **Bounded growth** - Per-run trimming, and archiving removes finished runs' streams from Redis
- **Async emission** - Events don't block task execution

## Performance Considerations

- **Write Performance**: <1ms per event (async)
- **Storage**: ~100 bytes per event
- **Query Performance**:
  - Full timeline (1000 events): ~10ms
  - Filtered timeline: ~5ms
  - Execution summary: ~2ms
- **Impact on task execution**: +0.5ms async (non-blocking)

## Troubleshooting

### Missing Events

If events are missing:
1. Check worker has EventStore initialized
2. Verify Redis stream exists: `{shard:N}:events:{workflow_id}` (if the run was archived, its events are in the archive manifest)
3. Check max_events_per_workflow setting

### Timeline Gaps

If timeline has gaps:
1. Some workers may not emit events (add event emission)
2. Event level filtering may exclude events
3. Events may have been trimmed (check `max_events_per_workflow`)

## Task-Specific Timeline

For detailed visibility into individual task execution, see [Task Timeline Documentation](task_timeline.md). Key features:

- **Task Timeline Retrieval** - Get all events for a specific task
- **Task Execution Details** - Comprehensive execution information including timing, status, and results
- **API** - `GET /tasks/{id}/events`; the task page in the web UI shows the same timeline

Example:
```python
# Get task-specific timeline
events = await event_store.get_task_timeline(workflow_id, task_id)

# Get detailed execution info
details = await event_store.get_task_execution_details(workflow_id, task_id)
```

## Future Enhancements

- **Event Webhooks** - Real-time event streaming
- **Event Aggregation** - Rollup events for long workflows
- **Custom Events** - User-defined event types
- **Event Export** - Export to external systems (Datadog, etc.)

## Conclusion

The event timeline provides complete visibility into workflow execution, enabling debugging, performance analysis, and audit trails. With comprehensive event coverage across all workers, you can understand exactly what happened during any workflow execution.