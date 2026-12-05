# Signal Send and Broadcast Documentation

## Overview

Gleitzeit supports three types of signal operations for workflow synchronization and communication:
- **Wait** - Wait for signals to arrive (`signal/wait`, `signal/wait_any`, `signal/wait_all`)
- **Send** - Send signals to the current workflow or to specific workflow runs
- **Broadcast** - Send a signal to every workflow that is waiting for it right now

Signal tasks are ordinary tasks: `type: signal`, a `method`, and the parameters
under `params:`. See `examples/signal_workflow.yaml` and
`examples/signal_consumer_workflow.yaml` for a runnable producer/consumer pair.

## Signal Task Types

### 1. Signal Wait Operations

Wait for one or more signals before proceeding. The task is `waiting` until the
signal(s) arrive; it then completes and its dependents run.

#### `signal/wait` - Wait for a single signal
```yaml
- name: wait_for_approval
  type: signal
  method: signal/wait
  params:
    signal_name: approval-signal
    timeout: 60          # optional, seconds
```

Result: `{"signal_received": true, "signal_name": "approval-signal", "payload": {...}}`

#### `signal/wait_any` - Wait for any of multiple signals
```yaml
- name: wait_for_any
  type: signal
  method: signal/wait_any
  params:
    signal_names: [signal-a, signal-b, signal-c]
    timeout: 60
```

The first of the signals to arrive completes the task. Result as for `signal/wait`
(with the name of the signal that arrived).

#### `signal/wait_all` - Wait for all specified signals
```yaml
- name: wait_for_all
  type: signal
  method: signal/wait_all
  params:
    signal_names: [config-ready, data-loaded, auth-complete]
    timeout: 120
```

The task completes once every listed signal has arrived. Result:
`{"signal_received": true, "signals": {"config-ready": {...}, "data-loaded": {...}, ...}}`
(signal name -> payload).

#### Timeouts

If `timeout` is set and the signal(s) have not arrived in time, the task fails
with `Signal wait timed out` (`SignalTimeoutError`). This failure is final - it
is not retried - so, under the hard-fail policy, the workflow fails. Without a
`timeout` a wait task waits indefinitely (cancel the workflow with
`POST /workflows/{id}/cancel` if needed).

### 2. Signal Send Operation

Send a signal to the current workflow or specific target workflows.

#### Send to Current Workflow (Default)
```yaml
- name: send_internal
  type: signal
  method: signal/send
  params:
    signal_name: process-complete
    payload:
      status: success
      processed_items: 100
    # No target_workflows - sends to the current workflow
```

#### Send to Specific Workflows
```yaml
- name: notify_others
  type: signal
  method: signal/send
  params:
    signal_name: data-ready
    target_workflows: [<workflow-id-1>, <workflow-id-2>]   # workflow run ids
    payload:
      data_location: /path/to/data
      format: json
```

`target_workflows` are workflow run ids (as returned on submit), not workflow names.

A sent signal is kept in the target workflow's signal mailbox until a task
waits for it, so the waiting task may also start *after* the signal was sent
(for up to `handlers.signal.config.signal_registry_ttl`, default 3600 s).
Each sent signal wakes the tasks waiting for it once.

### 3. Signal Broadcast Operation

Deliver a signal to every workflow that has a task waiting for this signal name.

```yaml
- name: system_announcement
  type: signal
  method: signal/broadcast
  params:
    signal_name: maintenance-mode
    payload:
      message: System entering maintenance
      duration: 3600
    # No target needed
```

A broadcast reaches the workflows that are waiting for the signal **at the time
it is sent** (including the sending workflow itself, if one of its tasks is
waiting). It is not stored for workflows that start waiting later - use
`signal/send` with `target_workflows` for that. (In 0.0.7 a broadcast only
reached the sending workflow; this is fixed in 0.0.8.)

## Implementation Architecture

### Signal Handler Methods

The `SignalHandler` class implements the following methods:

| Method | Description | Required Params | Optional Params |
|--------|-------------|-----------------|-----------------|
| `signal/wait` | Wait for a single signal | `signal_name` | `timeout` |
| `signal/wait_any` | Wait for any signal from a list | `signal_names` | `timeout` |
| `signal/wait_all` | Wait for all signals in a list | `signal_names` | `timeout` |
| `signal/send` | Send signal to workflow(s) | `signal_name` | `payload`, `target_workflows` |
| `signal/broadcast` | Broadcast to waiting workflows | `signal_name` | `payload` |

`payload` must be a dictionary; `signal_names` must be a non-empty list without duplicates.

### Execution Flow

1. **Signal Send/Broadcast Tasks**:
   - SignalHandler validates parameters
   - Returns COMPLETED status with `emit_signal: true` metadata
   - TaskExecutionWorker detects the flag and writes the signal into each target
     workflow's signal stream (`{shard:N}:workflow:signals:<workflow_id>`), sets
     `signal:registry:<workflow_id>:<signal_name>` (with TTL) and adds that key
     to the index `signal:announced`
   - For a broadcast, the targets are the workflows that currently have a task
     waiting for the signal name

2. **Signal Wait Tasks**:
   - SignalHandler validates parameters
   - Returns WAITING status
   - TaskExecutionWorker registers the task in the waiters set of every signal
     name it waits for (`{shard:N}:signal:waiters:<workflow_id>:<name>`) and, with
     a `timeout`, in `{shard:0}:global:signal:timeouts`
   - SignalWorker (the elected leader, every 0.5 s) reads `signal:announced`,
     delivers each signal to its waiting tasks and fails tasks whose timeout passed
   - Task completes when signal(s) arrive or fails when the timeout passes

The SignalWorker does not scan the keyspace; it reads the `signal:announced`
index (a re-index every 5 minutes is a safety net).

### Scoping Rules

- **Send without targets**: Signal is sent only to the current workflow
- **Send with targets**: Signal is sent only to the specified workflow ids
- **Broadcast**: Signal is sent to every workflow currently waiting for it

## Complete Examples

### Example 1: Internal Workflow Coordination
```yaml
name: data-processing
tasks:
  - name: process_data
    type: python
    params:
      code: |
        result = {"processed": True}

  - name: signal_complete
    type: signal
    method: signal/send
    depends_on: [process_data]
    params:
      signal_name: processing-done

  - name: cleanup_task
    type: signal
    method: signal/wait
    depends_on: [signal_complete]
    params:
      signal_name: processing-done
      timeout: 30

  - name: final_cleanup
    type: python
    depends_on: [cleanup_task]
    params:
      code: |
        result = {"cleaned_up": True}
```

### Example 2: Cross-Workflow Communication
```yaml
# Consumer workflow - submit it first
name: data-consumer
tasks:
  - name: wait_for_data
    type: signal
    method: signal/wait
    params:
      signal_name: data-available
      timeout: 300

  - name: process_data
    type: python
    depends_on: [wait_for_data]
    params:
      code: |
        received = inputs["wait_for_data"]
        result = {"received": received}
```

```yaml
# Producer workflow
name: data-producer
tasks:
  - name: generate_data
    type: python
    params:
      code: |
        result = {"data_id": "12345"}

  - name: notify_consumers
    type: signal
    method: signal/send
    depends_on: [generate_data]
    params:
      signal_name: data-available
      target_workflows: [<consumer-workflow-id>]
      payload:
        data_id: "12345"
        size: 1024
```

If the consumer's workflow id is not known to the producer, use
`signal/broadcast` instead (the consumer must already be waiting).

### Example 3: Broadcast to Waiting Workflows
```yaml
# Worker workflow (multiple instances, submitted first)
name: worker
tasks:
  - name: monitor_system
    type: signal
    method: signal/wait
    params:
      signal_name: system-maintenance

  - name: graceful_shutdown
    type: python
    depends_on: [monitor_system]
    params:
      code: |
        result = {"state_saved": True}
```

```yaml
# Admin workflow
name: admin-operations
tasks:
  - name: announce_maintenance
    type: signal
    method: signal/broadcast
    params:
      signal_name: system-maintenance
      payload:
        start_time: "2024-01-01T22:00:00Z"
        expected_duration: 7200
```

## Testing

### Unit Tests
Run the signal tests:
```bash
pytest tests/test_signal_send_handler.py tests/test_signal_registry.py -v
```

### End-to-end
Run the example pair against a running Gleitzeit (`gleitzeit serve`):
```bash
gleitzeit submit examples/signal_consumer_workflow.yaml
gleitzeit submit --wait examples/signal_workflow.yaml
```

## Best Practices

1. **Use appropriate scoping**:
   - Use default (current workflow) for internal coordination
   - Use targeted send for specific inter-workflow communication
   - Use broadcast for workflows that are already waiting

2. **Include meaningful payloads**:
   - Add context information to help receiving tasks
   - Include timestamps for debugging
   - Payloads must be JSON-serializable dictionaries

3. **Set reasonable timeouts**:
   - Set timeouts on wait operations
   - A timeout fails the task (and the workflow) - it is not retried

4. **Naming conventions**:
   - Use descriptive signal names (e.g., `user-registration-complete`)
   - Be consistent across workflows
   - Avoid `,` in signal names

## Migration Guide

If you have existing workflows using the old signal format:

### Old Format (Single Target)
```yaml
params:
  signal_name: my-signal
  target_workflow: workflow-123      # single string - no longer read
```

### New Format (Multiple Targets)
```yaml
params:
  signal_name: my-signal
  target_workflows: [workflow-123]   # list of workflow ids
```

### For Current Workflow
Simply omit the `target_workflows` parameter:
```yaml
- name: send
  type: signal
  method: signal/send
  params:
    signal_name: my-signal
    # Automatically sends to current workflow
```

## Troubleshooting

### Common Issues

1. **Signal not received**:
   - Check workflow ids match exactly (run ids, not names)
   - Verify signal names are identical (case-sensitive)
   - Ensure a SignalWorker is running (one is elected leader and delivers all signals)

2. **Broadcast not working**:
   - Confirm the method is `signal/broadcast`
   - The receiving workflows must already be waiting when the broadcast is sent

3. **Timeout errors**:
   - Increase timeout value
   - Check if sender task is executing
   - Verify dependencies are correctly set

4. **Workflow stuck from 0.0.7** (waiting for a signal that was never delivered):
   cancel it with `POST /workflows/{id}/cancel` (with the API token).

### Debug Tips

Enable debug logging for signal operations:
```python
import logging
logging.getLogger('gleitzeit.handlers.signal').setLevel(logging.DEBUG)
logging.getLogger('gleitzeit.workers.signal_worker').setLevel(logging.DEBUG)
```

Inspect signal state in Redis:
```bash
redis-cli SMEMBERS signal:announced                       # sent, not yet delivered
redis-cli XRANGE "{shard:N}:workflow:signals:<workflow_id>" - +   # a workflow's mailbox
redis-cli ZRANGE "{shard:0}:global:signal:timeouts" 0 -1 WITHSCORES
```

## API Reference

### SignalHandler Class

```python
from gleitzeit.handlers.signal import SignalHandler

# Get supported capabilities
capabilities = SignalHandler.get_capabilities()
# Returns: {
#     'protocol': 'signal/v1',
#     'task_types': ['signal', 'sync', 'event'],
#     'methods': {...}
# }
```

### Task Model

```python
from gleitzeit.core.models import Task

task = Task(
    id="signal-task-1",
    name="Send Notification",
    workflow_id="workflow-123",
    protocol="signal/v1",
    method="signal/send",
    params={
        "signal_name": "notification",
        "payload": {"message": "Hello"},
        "target_workflows": ["workflow-456"]
    }
)
```

### StatelessSignalManager

`gleitzeit.signals.stateless_signal_manager.StatelessSignalManager` is not used
by the workers any more: signals are written by the TaskExecutionWorker and
delivered by the SignalWorker as described above.
