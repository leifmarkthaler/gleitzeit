# Gleitzeit Retry Mechanism Documentation

## Table of Contents
1. [Overview](#overview)
2. [Architecture](#architecture)
3. [Configuration](#configuration)
4. [Retry Strategies](#retry-strategies)
5. [Retry Decision Logic](#retry-decision-logic)
6. [Budget System](#budget-system)
7. [Monitoring & Metrics](#monitoring--metrics)
8. [Examples](#examples)
9. [Troubleshooting](#troubleshooting)
10. [Best Practices](#best-practices)

## Overview

The Gleitzeit retry mechanism provides a robust, stateless, and scalable approach to handling task failures. It features:

- **Centralized retry management** via dedicated RetryWorker
- **Stateless operation** with all state stored in Redis
- **Configurable retry strategies** (exponential backoff, linear, fixed)
- **Only transient errors are retried** (network errors, timeouts, HTTP 5xx,
  lost task attempts); errors in task code or parameters fail the task at once,
  regardless of `retry:`
- **Retry budgeting** to prevent retry storms
- **Metrics** in Redis for monitoring

### Key Components

1. **RetryWorker** - Centralized worker that makes retry decisions
2. **StatelessRetryService** - Core retry logic and state management
3. **TimerWorker** - Manages delayed retry execution
4. **TaskExecutionWorker** - Executes retried tasks
5. **WorkflowReconciliationWorker** - Reports lost task attempts (still running
   past `timeout` + 60 s) as failures with `error_type: TaskLost`, which are retried

## Architecture

### Retry Flow

```mermaid
graph TD
    A[Task Fails in TaskExecutionWorker<br/>or lost attempt found by ReconciliationWorker] -->|Emit failure| B[task:failed stream]
    B --> C[RetryWorker processes failure]
    C --> D{Should Retry?}
    D -->|Yes| E[Schedule via Timer]
    D -->|No| F[Mark as Permanently Failed]
    E --> G[Timer metadata + due index<br/>shard:N:timer:due]
    G --> H[TimerWorker reads due index]
    H -->|Timer expires| I[Emit to task:ready stream]
    I --> J[TaskExecutionWorker executes retry]
    J -->|Success| K[Task Completed]
    J -->|Failure| A
    F --> L[Add to tasks:failed set]
    F --> M[Emit to task:permanently_failed]
    M --> N[DependencyWorker fails workflow<br/>and blocks tasks not yet run]
```

### Component Interactions

```
┌─────────────────────────────────────────────────────────────┐
│                         Redis State                          │
│                                                              │
│  ┌─────────────┐  ┌──────────────┐  ┌──────────────┐      │
│  │Configuration│  │Retry Budgets │  │   Metrics    │      │
│  │  Hierarchy  │  │Token Buckets │  │  & Events    │      │
│  └─────────────┘  └──────────────┘  └──────────────┘      │
│         ↑                ↑                   ↑              │
└─────────┼────────────────┼───────────────────┼──────────────┘
          │                │                   │
    ┌─────┴──────┐  ┌──────┴──────┐  ┌────────┴────────┐
    │RetryWorker │  │RetryService │  │  EventStore    │
    │            │──│ (Stateless) │──│                │
    └────────────┘  └─────────────┘  └────────────────┘
```

### State Storage in Redis

All retry state is stored in Redis using the following key structure:

```
# Configuration
retry:config:global                      # Global defaults
retry:config:workflow:{workflow_id}      # Workflow-specific overrides
retry:config:task:{workflow_id}:{task_id} # Task-specific overrides

# Retry Budgets (Token Buckets)
retry:budget:workflow:{workflow_id}      # Per-workflow budget
retry:budget:service:{service_name}      # Per-service budget
retry:budget:refill:workflow:{workflow_id}  # Last refill timestamp
retry:budget:refill:service:{service_name}

# Metrics
retry:metrics:{workflow_id}              # Hash of retry counters
retry:metrics:window:{workflow_id}       # Sliding window (sorted set)
retry:events:{workflow_id}               # Event stream for audit

# Task State
{shard:N}:task:status:{task_id}         # Task status including retry_count, last_error
{shard:N}:timer:metadata:{workflow_id}:{task_id}  # Scheduled retry (timer_type: retry)
{shard:N}:timer:due                     # Due index of the shard's timers (sorted set)
{shard:N}:workflow:tasks:failed:{workflow_id}  # Set of permanently failed tasks
{shard:N}:workflow:tasks:blocked:{workflow_id} # Set of blocked tasks
```

## Configuration

### Configuration Hierarchy

The usual way to configure retries is on the task itself:

```yaml
tasks:
  - name: fetch
    type: http
    retry:
      max_attempts: 4      # 1 run + up to 3 retries (or: max_retries: 3)
      delay: 1.0           # base delay in seconds
      backoff: exponential # exponential (with jitter) | linear | fixed
      max_delay: 30
    params:
      url: https://api.example.com/data
```

Accepted keys in a task's `retry:` (`_create_retry_config` in
`workers/workflow_loader_worker_v2.py`):

| Key | Meaning | Default |
|-----|---------|---------|
| `max_attempts` | total runs (retries = `max_attempts - 1`) | - |
| `max_retries` | number of retries (used if `max_attempts` is absent) | 2 |
| `backoff` (or `strategy`) | `exponential` (always with jitter), `linear`, `fixed` | `exponential` |
| `delay` (or `base_delay`) | base delay in seconds | 1.0 |
| `max_delay` | cap in seconds | 30.0 |
| `multiplier` | backoff multiplier | 2.0 |

Other keys (e.g. `initial_delay`, `backoff_multiplier`) are ignored; `jitter`
is stored but has no effect (exponential backoff always uses full jitter).

Tasks without `retry:` get 2 retries. Remember that only transient errors are
retried (see [Retry Decision Logic](#retry-decision-logic)) - an exception in a
Python task fails it immediately regardless of `retry:`.

Resolution order (most specific wins):

1. **Runtime task override** - `retry:config:task:{workflow_id}:{task_id}` (via `retry:configure`)
2. **The task's `retry:`** from the workflow definition
3. **Runtime workflow override** - `retry:config:workflow:{workflow_id}`
4. **Global runtime config** - `retry:config:global`
5. **Defaults** - 2 retries, 1s base delay, exponential backoff with jitter, 30s max

Note: the workflow loader stores a `retry` setting for *every* task (with the
defaults when the task has no `retry:`), so levels 3 and 4 are currently never
reached for tasks of submitted workflows; only a runtime task override (level 1)
takes precedence over the task's own settings.

### Configuration Options

```python
{
    # Maximum number of retry attempts
    'max_retries': 2,              # Default: 2

    # Initial delay before first retry (seconds)
    'base_delay': 1.0,             # Default: 1.0

    # Maximum delay between retries (seconds)
    'max_delay': 30.0,             # Default: 30.0

    # Multiplier for exponential backoff
    'multiplier': 2.0,             # Default: 2.0

    # Retry strategy
    'strategy': 'exponential_jitter',  # Options: exponential, exponential_jitter,
                                       #          linear, fixed
}
```

These are the keys of the stored retry configuration (the loader maps a task's
`retry:` to them). Budgets are not part of it: the token buckets use the
service's built-in default of 100 retries/minute (see [Budget System](#budget-system)).

### Setting Configuration

#### Via the worker configuration

Not supported: the RetryWorker creates its `StatelessRetryService` with the
built-in defaults; retry settings in the `workers:` section of `gleitzeit.yaml`
are not read. Configure retries on the task (`retry:`) instead.

#### Via `StatelessRetryService` (Runtime)

There is no HTTP API for retry configuration; these calls write the Redis keys
directly (see the note on the resolution order above):
```python
# Set global configuration
await retry_service.set_retry_config({
    'max_retries': 3,
    'base_delay': 2.0
})

# Set workflow-specific configuration
await retry_service.set_retry_config(
    {'max_retries': 5, 'strategy': 'linear'},
    workflow_id='critical_workflow'
)

# Set task-specific configuration
await retry_service.set_retry_config(
    {'max_retries': 1, 'base_delay': 5.0},
    workflow_id='workflow_123',
    task_id='important_task'
)
```

#### Via Configuration Stream
```python
# Emit configuration update (stream "{shard:N}:retry:configure", consumed by the RetryWorker)
await redis.xadd('{shard:0}:retry:configure', {
    b'type': b'workflow',
    b'workflow_id': b'workflow_123',
    b'config': json.dumps({
        'max_retries': 5,
        'base_delay': 2.0,
        'strategy': 'exponential_jitter'
    }).encode()
})
```

## Retry Strategies

### 1. Exponential Backoff
Delay increases exponentially with each attempt.

```python
delay = base_delay * (multiplier ** attempt)
# Example: 1s, 2s, 4s, 8s, 16s...
```

### 2. Exponential Backoff with Jitter
Adds randomization to prevent thundering herd ("full jitter"). This is what
`backoff: exponential` (the default) uses.

```python
exp_delay = base_delay * (multiplier ** attempt)
final_delay = min(random.uniform(0, exp_delay), max_delay)
# Example: a random delay in [0, 1s], [0, 2s], [0, 4s], [0, 8s]...
```

(`attempt` is the number of retries so far, starting at 0.)

### 3. Linear Backoff
Delay increases linearly.

```python
delay = base_delay * (attempt + 1) * multiplier
# Example: 2s, 4s, 6s, 8s, 10s...
```

### 4. Fixed Delay
Constant delay between retries.

```python
delay = base_delay
# Example: 5s, 5s, 5s, 5s...
```

## Retry Decision Logic

The retry decision process follows this logic:

```mermaid
graph TD
    A[Task Failure] --> B{Is Error Retryable?}
    B -->|No| C[SKIP: Non-retryable error]
    B -->|Yes| D{Max Attempts Reached?}
    D -->|Yes| E[MAX_ATTEMPTS: Too many retries]
    D -->|No| F{Budget Available?}
    F -->|No| G[BUDGET_EXHAUSTED: Rate limited]
    F -->|Yes| J[RETRY: Schedule retry]
```

Any decision other than RETRY marks the task as permanently failed. A workflow
that has already finished (e.g. another task failed) gets no retries.

### Non-Retryable Errors

A failure is not retried if its `error_type` is in `non_retryable_errors` or its
error message contains one of `non_retryable_patterns`
(`core/stateless_retry_service.py`). Everything else is treated as transient.

`non_retryable_errors`: `CircuitOpenError`, `HandlerExecutionError`,
`ValidationError`, `AuthenticationError`, `AuthorizationError`, `NotFoundError`,
`ConfigurationError`, `SignalTimeoutError`, `ChildWorkflowFailed`.

`non_retryable_patterns` (case-insensitive substring of the error message):
`[TASK_EXECUTION_FAILED]`, `[INVALID_PARAMS]`, `[TASK_PARAMETER_ERROR]`,
`[VALIDATION_FAILED]`, `HandlerExecutionError`, `Missing required parameter`,
`validation`, `invalid`, `not found`, `permission denied`, `unauthorized`,
`forbidden`.

#### Handler-Level Errors (Non-Retryable)
- `HandlerExecutionError` - Handler code execution failures (wraps underlying errors)
  - Python execution errors (ZeroDivisionError, ValueError, etc.)
  - SQL syntax errors
  - Script compilation errors
  - Any programming/logic error in handler code
- `ValidationError` - Input validation failures
- `AuthenticationError` - Authentication failures (wrong credentials)
- `AuthorizationError` - Permission denied
- `NotFoundError` - Resource not found
- `ConfigurationError` - Misconfiguration (e.g. no handler for the task type)
- `SignalTimeoutError` - A signal wait timed out
- `CircuitOpenError` - Circuit breaker is open (note: the Ollama/vLLM handlers
  currently report an open circuit as a plain failure, which *is* retried)

#### Error Propagation
When a handler encounters an error, it's wrapped in `HandlerExecutionError`:
```python
# Original Python error
ZeroDivisionError: division by zero

# Wrapped as HandlerExecutionError
[TASK_EXECUTION_FAILED] Python execution failed: ZeroDivisionError: division by zero
  error_type: HandlerExecutionError
  original_error_type: ZeroDivisionError
  handler_type: python
```

### Retryable Errors

Transient errors are retried, for example:

- Network errors (connection refused/reset, DNS errors)
- Timeouts (e.g. `HTTP request timed out after 30s`)
- HTTP 5xx responses (the HTTP handler reports them as failures unless the task
  sets `expected_status`; 4xx responses are returned as a normal result)
- Lost task attempts (`error_type: TaskLost`, see [Lost Task Attempts](#lost-task-attempts))

Note the message patterns: a transient error whose message contains e.g.
`not found` or `invalid` is not retried.

### Lost Task Attempts

A task that is still `running` longer than its `timeout` + 60 s (default
timeout 300 s) can no longer produce a result - its worker died, or its result
was lost. The WorkflowReconciliationWorker (every 60 s) records the attempt as
`lost` and emits a failure with `error_type: TaskLost` and the resolved task
payload to `task:failed`. The RetryWorker treats it like any transient failure:
it is retried according to the task's `retry:`, or the workflow fails when no
retries are left. A result that still arrives later is dropped as a duplicate.

## Budget System

The retry budget system prevents retry storms using a token bucket algorithm.

### How It Works

1. **Token Bucket**: Each workflow/service has a bucket with tokens
2. **Token Consumption**: Each retry attempt consumes one token
3. **Token Refill**: Tokens refill at a configured rate
4. **Budget Exhaustion**: No retries when tokens depleted

### Budget Levels

Each retry consumes a token from exactly one bucket:

```python
# Service-level budget (the task's method has a service prefix, e.g. "http/get" -> "http";
# shared across workflows) - almost every task
retry:budget:service:{service_name}  # 25 tokens, refilled at 25/minute

# Workflow-level budget (tasks whose method has no "/")
retry:budget:workflow:{workflow_id}  # 50 tokens, refilled at 50/minute
```

### Budget Configuration

The bucket sizes derive from the service's `budget_per_minute` (default 100:
service = 1/4, workflow = 1/2). The RetryWorker always uses the default; it is
not configurable through `gleitzeit.yaml` or the retry configuration.
`budget_per_hour` exists in the service but is not used.

### Emergency Budget Reset

```python
# Reset budget for a workflow
await redis.xadd('{shard:0}:retry:configure', {
    b'type': b'reset_budget',
    b'workflow_id': b'workflow_123'
})

# Reset a service budget
await redis.xadd('{shard:0}:retry:configure', {
    b'type': b'reset_budget',
    b'service_name': b'http'
})
```

## Monitoring & Metrics

### Available Metrics

The retry system tracks comprehensive metrics:

```python
# Get retry metrics for a workflow
metrics = await retry_worker.get_retry_metrics('workflow_123')

# Metrics include:
{
    'workflow_id': 'workflow_123',
    'total_retries': 42,
    'successful_retries': 0,     # record_retry_success() is not called by the workers
    'failed_retries': 4,         # tasks that failed permanently
    'recent_retries_count': 12,  # retries in the last hour
    'success_rate': 0.0,
    'error_distribution': {
        'Exception': 35,
        'TaskLost': 7
    }
}
```

### Monitoring Queries

```bash
# Check retry metrics
redis-cli HGETALL retry:metrics:workflow_123

# Check budget status
redis-cli GET retry:budget:workflow:workflow_123

# View retry events (last 10)
redis-cli XREVRANGE retry:events:workflow_123 + - COUNT 10

# Check scheduled retries (timers of shard N; retries have timer_type "retry")
redis-cli ZRANGE "{shard:N}:timer:due" 0 -1 WITHSCORES
```

### Alerting Thresholds

Suggested alerts (there is no built-in alerting):

- many retries per minute (`recent_retries_count`, `total_retries`)
- tasks failing with `retry_decision: budget_exhausted`
- a growing number of `TaskLost` failures (workers dying)

## Error Registry

### Centralized Error System

Gleitzeit uses a centralized error registry (`core/errors.py`) with standardized error codes:

```python
from gleitzeit.core.errors import (
    HandlerExecutionError,
    ErrorCode,
    GleitzeitError
)

# Handler wraps execution errors
try:
    result = execute_python_code(code)
except Exception as e:
    raise HandlerExecutionError(
        message=f"Python execution failed: {e}",
        task_id=task.id,
        handler_type="python",
        original_error=str(e),
        original_error_type=type(e).__name__
    )
```

### Error Code Ranges

- `-29999 to -29000`: Task execution errors
- `-28999 to -28000`: Workflow errors
- `-27999 to -27000`: Queue and scheduling errors
- `-26999 to -26000`: Persistence errors
- `-25999 to -25000`: Network and communication errors

### HandlerExecutionError

The `HandlerExecutionError` is the standard wrapper for all handler-level failures:

```python
class HandlerExecutionError(TaskError):
    """
    Wraps handler-specific errors for consistent retry decisions.
    Always uses ErrorCode.TASK_EXECUTION_FAILED (-29002).
    """

    def __init__(self,
                 message: str,
                 task_id: Optional[str] = None,
                 handler_type: Optional[str] = None,
                 original_error: Optional[str] = None,
                 original_error_type: Optional[str] = None):
        # Stores original error details in metadata
        # Non-retryable: error_type HandlerExecutionError / [TASK_EXECUTION_FAILED]
```

### Error Flow Example

```mermaid
graph LR
    A[Python Code] -->|ZeroDivisionError| B[Python Handler]
    B -->|Wrap Error| C[HandlerExecutionError]
    C -->|Emit to Stream| D[task:failed]
    D --> E[RetryWorker]
    E -->|Check Error Type| F{Is HandlerExecutionError?}
    F -->|Yes| G[Skip Retry]
    F -->|No| H[Check Retry Policy]
```

## Dependency Blocking

### Overview

When a task permanently fails (retries exhausted or a non-retryable error), the workflow fails (hard-fail policy) and the tasks that will not run are marked `blocked`. A failed workflow can be resumed in place with `POST /workflows/{id}/retry` (or a single task with `POST /tasks/{id}/retry`).

### How It Works

1. **Task Failure**: When a task exhausts its retry attempts, RetryWorker marks it as permanently failed
2. **Failed Set Update**: The task is added to the `tasks:failed` set for the workflow
3. **Final Failure Event**: RetryWorker emits `task:permanently_failed`. The first,
   retryable failure (`task:failed`) is only seen by the RetryWorker - the workflow
   keeps running while a retry is pending.
4. **Workflow Fails**: DependencyWorker receives the event, marks the workflow
   `failed` and the tasks that have not run yet as blocked
5. **Nothing New Starts**: tasks of other branches that are already running may
   finish, but no further tasks are dispatched, and pending retries/timers of the
   workflow are dropped
6. **Retries keep their inputs**: a retry re-runs exactly the task message that
   failed (resolved parameters and `inputs` included)

### Task States

Tasks can be in the following states related to failure and blocking:

- **pending**: Task is waiting to be executed
- **running**: Task is currently being executed
- **scheduled**: Task waits for a timer (e.g. a retry delay)
- **completed**: Task finished successfully
- **failed**: Task failed permanently (retries exhausted or non-retryable error)
- **blocked**: Task will not run because the workflow failed
- **skipped**: Task was skipped due to validation

### Redis Keys for Tracking

```bash
# Failed tasks set (tasks that permanently failed)
{shard:N}:workflow:tasks:failed:{workflow_id}

# Blocked tasks set (tasks blocked by failed dependencies)
{shard:N}:workflow:tasks:blocked:{workflow_id}

# Task status (includes blocked_by and blocked_reason)
{shard:N}:task:status:{task_id}
```

### Example Scenario

```yaml
# Workflow with dependencies
tasks:
  - name: task1
    description: "Fetch Data"
    type: http
    method: http/get
    params:
      url: https://api.example.com/data
    retry:
      max_retries: 2
  - name: task2
    description: "Process Data"
    type: python
    depends_on: [task1]
    params:
      code: |
        result = {"rows": len(inputs["task1"])}
  - name: task3
    description: "Store Data"
    type: python
    depends_on: [task2]
    params:
      code: |
        result = {"stored": True}
```

If `task1` fails after 2 retries (e.g. the API keeps answering 503):
1. `task1` is marked as `failed` and added to `tasks:failed`
2. The workflow is marked `failed` immediately
3. `task2` and `task3` are marked as `blocked` with reason "Workflow failed: task task1 failed permanently"
4. Once the API is back, `POST /workflows/{id}/retry` runs `task1` again and unblocks the others

### Querying Blocked Tasks

```python
# Get all blocked tasks for a workflow
blocked_tasks = await redis.smembers(
    f"{{shard:{shard}}}:workflow:tasks:blocked:{workflow_id}"
)

# Get blocking details for a specific task
task_data = await redis.hgetall(
    f"{{shard:{shard}}}:task:status:{task_id}"
)
blocked_by = task_data.get(b'blocked_by')
blocked_reason = task_data.get(b'blocked_reason')
```

## Examples

### Example 1: Basic Retry Configuration

```yaml
tasks:
  - name: fetch
    type: http
    method: http/get
    params:
      url: https://api.example.com/data
    retry:
      max_attempts: 6      # up to 5 retries
      delay: 0.5
      max_delay: 10
      backoff: exponential
```

### Example 2: Handling Connection Errors

```python
# Task fails with a connection error
error = "HTTP client error: Cannot connect to host api.example.com:443"

# RetryWorker automatically:
# 1. Identifies as retryable error (no non-retryable type or pattern)
# 2. Checks retry count (attempt 0)
# 3. Verifies budget available
# 4. Schedules retry with exponential backoff
# 5. Retry executes after a random delay between 0 and 1s (full jitter)
```

### Example 3: HandlerExecutionError (Non-Retryable)

```yaml
# Python task with division by zero
- name: calculate_average
  type: python
  retry:
    max_attempts: 5        # has no effect for this error
  params:
    code: |
      total = 100
      count = 0
      average = total / count  # ZeroDivisionError

# Result:
# 1. Python handler catches ZeroDivisionError
# 2. Wraps in HandlerExecutionError
# 3. Error message: "[TASK_EXECUTION_FAILED] Python execution failed: ZeroDivisionError: division by zero"
# 4. RetryWorker sees error_type: HandlerExecutionError
# 5. Immediately marks as non-retryable (retry_decision: skip)
# 6. Task marked as permanently failed
# 7. The workflow fails; tasks not yet run are blocked
```

### Example 4: Disabling Retries for a Task

```yaml
- name: send_payment
  type: http
  method: http/post
  params:
    url: https://payments.example.com/charge
  retry:
    max_attempts: 1      # run once, never retry
```

The list of non-retryable errors and patterns is fixed in
`StatelessRetryService`; it cannot be changed per task.

### Example 5: Manual Retry (Resume)

```bash
# Resume a failed workflow: its failed tasks run again, blocked tasks are unblocked
curl -X POST -H "X-API-Key: $(gleitzeit token)" \
  http://localhost:8000/workflows/<workflow_id>/retry

# Or a single failed task
curl -X POST -H "X-API-Key: $(gleitzeit token)" \
  http://localhost:8000/tasks/<task_id>/retry
```

(The RetryWorker's `retry:check` stream still exists, but the retry it schedules
is dropped when the workflow has already failed - use the endpoints above.)

## Troubleshooting

### Common Issues and Solutions

#### 1. Tasks Not Retrying

**Symptoms**: Tasks fail but no retries occur

**Check**:
```bash
# Are RetryWorker and TimerWorker running?
gleitzeit ps

# Why was the task not retried? (skip = non-retryable error,
# max_attempts, budget_exhausted)
redis-cli HGET "{shard:N}:task:status:{task_id}" retry_decision
redis-cli HGET "{shard:N}:task:status:{task_id}" retry_metadata

# Check if task has a pending retry timer
redis-cli HGETALL "{shard:N}:timer:metadata:{workflow_id}:{task_id}"

# Check task retry count
redis-cli HGET "{shard:N}:task:status:{task_id}" retry_count

# Check budget
redis-cli GET retry:budget:service:{service_name}
```

**Solutions**:
- Ensure both RetryWorker and TimerWorker are running
- Increase `max_attempts` in the task's `retry:` if retry_count reached the limit
- Reset budget if exhausted
- Check if the error is non-retryable (code errors, parameter errors, the message patterns listed above)

#### 2. Retry Storm

**Symptoms**: Too many retries causing system overload

**Check**:
```bash
# Check retry rate
redis-cli HGET retry:metrics:{workflow_id} total_retries

# Check budget consumption
redis-cli GET retry:budget:workflow:{workflow_id}
```

**Solutions**:
- Increase `delay` / reduce `max_attempts` in the tasks' `retry:`
- The service budgets (25 retries/minute per service) already cap retry storms
- To stop retries of a running workflow, cancel it (`POST /workflows/{id}/cancel`)

#### 3. Retries Delayed or Stuck

**Symptoms**: Retries not executing at expected time

**Check**:
```bash
# Check the shard's timer index (score = wake time)
redis-cli ZRANGE "{shard:N}:timer:due" 0 10 WITHSCORES

# Check TimerWorker status
gleitzeit ps
redis-cli ZRANGE "{shard:0}:workers:alive" 0 -1 WITHSCORES
```

**Solutions**:
- Restart TimerWorker if down
- Check system clock synchronization
- See [timer-system.md](timer-system.md)

#### 4. Tasks Blocked But Dependencies Succeeded

**Symptoms**: Tasks marked as blocked even though their own dependencies completed

(Expected under the hard-fail policy: when any task fails permanently, all tasks
not yet run are blocked. Resume with `POST /workflows/{id}/retry`.)

**Check**:
```bash
# Check failed tasks set
redis-cli SMEMBERS "{shard:N}:workflow:tasks:failed:{workflow_id}"

# Check blocked tasks set
redis-cli SMEMBERS "{shard:N}:workflow:tasks:blocked:{workflow_id}"

# Check specific task status
redis-cli HGETALL "{shard:N}:task:{workflow_id}:{task_id}"
```

**Solutions**:
- Ensure DependencyWorker is running
- Check which task failed (`blocked_by` on the blocked task)
- Resume the workflow instead of editing Redis by hand:
```bash
curl -X POST -H "X-API-Key: $(gleitzeit token)" \
  http://localhost:8000/workflows/{workflow_id}/retry
```

#### 5. Budget Always Exhausted

**Symptoms**: Budget depletes immediately

**Check**:
```bash
# Monitor budget refill
redis-cli GET retry:budget:service:{service_name}
redis-cli GET retry:budget:refill:service:{service_name}

# Check consumption pattern
redis-cli XRANGE retry:events:{workflow_id} - + COUNT 100
```

**Solutions**:
- Budget limits are not configurable (see [Budget System](#budget-system));
  refill the bucket with a `reset_budget` message on `{shard:N}:retry:configure`
- Reduce the number of retries / increase delays in the tasks' `retry:`

### Debug Commands

```bash
# Enable debug logging
export GLEITZEIT_LOG_LEVEL=DEBUG

# Retry attempts of a workflow (task, error type, attempt)
redis-cli XRANGE retry:events:{workflow_id} - +

# Check retry worker logs ("Retry decision for ...")
gleitzeit logs

# Monitor retry events in real-time
redis-cli --csv MONITOR | grep retry
```

## Best Practices

### 1. Configure Appropriately

```yaml
# For reliable services: quick retries
retry:
  max_attempts: 6
  delay: 0.5

# For unreliable third-party APIs: fewer, slower retries
retry:
  max_attempts: 3
  delay: 5.0
  max_delay: 60.0

# For non-critical background tasks: fixed delay
retry:
  max_attempts: 11
  delay: 60.0
  max_delay: 60.0
  backoff: fixed
```

### 2. Know Which Errors Are Retried

Exceptions raised in a Python task are wrapped as `HandlerExecutionError` and
never retried - whatever their type (`ConnectionError` included). Retries are
for failures outside the task's code: network errors and timeouts of the HTTP,
Ollama and vLLM handlers, HTTP 5xx, lost attempts. If Python code should retry
a flaky call, retry inside the code.

### 3. Monitor and Alert

```python
# Set up monitoring
async def monitor_retry_health():
    metrics = await retry_service.get_retry_metrics(workflow_id)

    if metrics['recent_retries_count'] > 100:
        alert("High retry rate detected", severity="warning")

    if metrics['error_distribution'].get('TaskLost', 0) > 0:
        alert("Lost task attempts (workers dying?)", severity="warning")
```

### 4. Test Retry Behavior

```python
# Unit test retry logic
async def test_retry_behavior():
    # Simulate failure
    context = RetryContext(
        task_id='test_task',
        workflow_id='test_workflow',
        error_type='ConnectionError',
        error_msg='Connection refused',
        current_attempt=0
    )

    decision, metadata = await retry_service.should_retry(context)
    assert decision == RetryDecision.RETRY  # (budget permitting)
    assert metadata['delay'] > 0
```

### 5. Handle Permanent Failures

Every decision other than RETRY (`skip`, `max_attempts`, `budget_exhausted`)
fails the task permanently and the workflow with it. Fix the cause and resume
the workflow with `POST /workflows/{id}/retry`, or replay it (see
[features/replay.md](features/replay.md)).

## Summary

The Gleitzeit retry mechanism provides:

- **Reliability**: Persistent retry scheduling survives failures
- **Scalability**: Stateless design enables horizontal scaling
- **Flexibility**: Configurable strategies and budgets
- **Observability**: Comprehensive metrics and events
- **Safety**: Only transient errors are retried; the budget system prevents retry storms

For additional support, refer to the troubleshooting guide or contact the platform team.